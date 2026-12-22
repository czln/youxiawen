"""Windows 本地推理子进程。由输入引擎托管，仅通过匿名管道接收临时上下文。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import socket
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ai_daemon as daemon  # noqa: E402
import ai_resources  # noqa: E402
import model_store  # noqa: E402
from decoder import load_vocab_index  # noqa: E402


class WindowsServer(daemon.LocalLlamaServer):
    """Only load the bundled accelerator in llama-server, never in a TSF host."""

    CUDA_FILES = ("ggml-cuda.dll", "cublas64_13.dll", "cublasLt64_13.dll", "cudart64_13.dll")

    def __init__(self, model, port, threads):
        self.bin = ai_resources.ROOT / "bin"
        gpu = self.bin / "cuda"
        self.cuda = (os.environ.get("YOUXIAWEN_FORCE_CPU") != "1" and
                     not gpu.is_symlink() and
                     all((gpu / name).is_file() and not (gpu / name).is_symlink()
                         for name in self.CUDA_FILES))
        # Keep plain and fill-in-the-middle prompt caches in different slots.
        slots = 3 if self.cuda else 2
        super().__init__(model, port=port, n_gpu_layers=99 if self.cuda else 0, n_threads=threads,
                         n_parallel=slots, ctx_size=1024 * slots,
                         api_key=secrets.token_urlsafe(32))

    def _launch(self, cmd, out, **options):
        if self.cuda:
            # Keep the plugin outside llama.cpp's auto-discovery directory.
            # Use an ASCII relative path even when the installation path is Chinese.
            options["cwd"] = self.bin
            env = options["env"]
            env["GGML_BACKEND_PATH"] = r"cuda\ggml-cuda.dll"
            env["PATH"] = str(self.bin / "cuda") + os.pathsep + env.get("PATH", "")
            # Both the context size and the number of offloaded layers are
            # fixed here. Avoid a second sizing pass over the weights.
            cmd.extend(["--fit", "off", "--device", "CUDA0"])
        return super()._launch(cmd, out, **options)

    def _wait_ready(self, wait_timeout):
        # verified_engine has already checked the complete GGUF. Build the
        # token lookup while the child loads its weights, not after /health.
        load_vocab_index(self.model_path).prepare_prefix_lookup()
        super()._wait_ready(wait_timeout)

    def start(self, wait_timeout=120.0):
        if self.cuda:
            try:
                return super().start(wait_timeout=min(15.0, wait_timeout))
            except daemon.LlamaStartupError:
                # Driver unavailable, insufficient VRAM, or a failed GPU load.
                # The CPU process starts fresh with no GPU libraries in its path.
                self.stop()
                self.cuda = False
                self.cfg.update(n_gpu_layers=0, n_parallel=2, ctx_size=2048)
        super().start(wait_timeout=wait_timeout)


def context(request):
    # No history, /record, file paths or arbitrary generation settings from the client.
    return {"req_id": request["id"], "session": "windows", "app": "Youxiawen",
            "prefix": request.get("prefix", ""), "suffix": request.get("suffix", "")}


def rank(state, request, *, left_only=False):
    result = {"id": request["id"]}
    raw = request.get("pinyin", "")
    candidates = request.get("candidates", [])[:9]
    if len(raw) >= 2 and len(candidates) > 1:
        ranked = state.rerank({**context(request), "pinyin": raw, "candidates": candidates},
                              left_only=left_only)
        if ranked.get("changed") and not ranked.get("error") and not ranked.get("stale"):
            result["order"] = ranked["order"]
    return result


def answer(state, request, threshold, rerank):
    common = context(request)
    candidates = request.get("candidates", [])[:9]
    raw = request.get("pinyin", "")
    result = rank(state, request) if rerank else {"id": request["id"]}
    if raw and (len(raw) < 2 or not candidates):
        return result
    composing = None
    if raw:
        composing = {"pinyin": raw, "preview": candidates[0], "candidates": candidates}
    prediction = state.predict({**common, "threshold": threshold, "composing": composing})
    if (prediction.get("show") and not prediction.get("stale") and
            (not raw or prediction.get("replace_composing"))):
        text = prediction["text"]
        first = prediction.get("first_word", "")
        if text.strip() and not any(ord(c) < 32 for c in text) and len(text.encode("utf-16-le")) <= 510:
            result["text"] = text
            result["first"] = first if first and text.startswith(first) else text
    return result


_output = threading.Lock()


def send(payload):
    with _output:
        sys.stdout.buffer.write(json.dumps(payload, separators=(",", ":")).encode("ascii") + b"\n")
        sys.stdout.buffer.flush()


class StreamingWorker:
    """Publish a small rank result before the slower multi-token completion."""

    def __init__(self, state, threshold, rerank, *, accelerated=False):
        self.state, self.threshold, self.rerank = state, threshold, rerank
        self.accelerated = accelerated
        self.condition = threading.Condition()
        self.pending = self.to_rank = None
        self.latest = 0
        self.stopped = False
        self.thread = threading.Thread(target=self._predict, daemon=True)
        self.thread.start()
        self.ranker = None
        if self.rerank:
            self.ranker = threading.Thread(target=self._rank, daemon=True)
            self.ranker.start()

    def submit(self, request):
        with self.condition:
            self.latest = request["id"]
            self.state.supersede_pending("Youxiawen", "windows", self.latest)
            # Keep reading the pipe while the CPU is busy. Each slot keeps at
            # most the last keystroke, even for a long burst in mid-sentence.
            # CUDA can prepare a fresh context between the first and second
            # letters. Don't compete with a post-commit completion for GPU time.
            prefetch = not self.accelerated or request.get("pinyin")
            self.to_rank = request if self.rerank and prefetch else None
            self.pending = None if self.rerank and request.get("pinyin") else request
            self.condition.notify_all()

    def _rank(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.stopped or self.to_rank is not None)
                if self.stopped:
                    return
                request, self.to_rank = self.to_rank, None
            pinyin = request.get("pinyin", "")
            if len(pinyin) < 2:
                # Prepare the next syllable while slot zero predicts the gray text.
                try:
                    self.state.rerank(context(request), prefetch_only=True)
                except Exception:
                    pass  # Prefetch is optional.
                if pinyin and request["id"] == self.latest:
                    send({"id": request["id"]})
                del request
                continue
            try:
                if request.get("prefix") and (request.get("suffix") or "")[:1] not in ("", "\r", "\n"):
                    # Do not delay the common end-of-line path. In mid-line
                    # edits, the full probe reuses the left-context results.
                    early = rank(self.state, request, left_only=True)
                    if "order" in early and request["id"] == self.latest:
                        send({**early, "stage": "provisional"})
                result = rank(self.state, request)
            except Exception:
                # A missed probe must not stall either the menu or prediction.
                result = {"id": request["id"]}
            with self.condition:
                if not self.stopped and request["id"] == self.latest:
                    send({**result, "stage": "rank"})
                    self.pending = request
                    self.condition.notify_all()
            del request, result

    def _predict(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.stopped or self.pending is not None)
                if self.stopped:
                    return
                request, self.pending = self.pending, None
                if not self.accelerated and request.get("pinyin") and self.condition.wait_for(
                    lambda: self.stopped or request["id"] != self.latest, timeout=0.07
                ):
                    continue
            try:
                result = answer(self.state, request, self.threshold, False)
            except Exception:
                result = {"id": request["id"]}
            with self.condition:
                current = not self.stopped and self.latest == request["id"]
            if current:
                send(result)
            del request, result

    def close(self):
        with self.condition:
            self.stopped = True
            self.pending = self.to_rank = None
            self.condition.notify_all()
        self.thread.join(timeout=0.25)
        if self.ranker:
            self.ranker.join(timeout=0.25)


def main():
    if not ai_resources.BUNDLED:
        raise RuntimeError("需要独立版运行目录")
    entries = model_store.catalog()
    if sys.argv[1:] == ["--check"]:
        if len(daemon.cw.load_vocab()) < 1_000_000 or len(entries) != 2:
            raise ValueError("公共词表或模型清单不完整")
        print("Embedded Python and public lexicon OK")
        return
    settings = json.loads((model_store.SUPPORT / "settings.json").read_text(encoding="utf-8"))
    entry = entries[settings["model"]]
    threshold = model_store.THRESHOLDS[settings["preset"]]
    model = model_store.SUPPORT / "Models" / entry["file"]
    # LocalLlamaServer.start checks the packaged model size and SHA-256 via
    # ai_resources.verified_engine before launching the server.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    threads = min(8, max(1, (os.cpu_count() or 4) // 2))
    server = WindowsServer(model, port, threads)
    stream = None
    try:
        streaming = sys.argv[1:] == ["--stream"]
        state = daemon.DaemonState(model_path=model, corpus_path=None, history_path=None, llama_server=server,
                                   parallel_rerank=streaming)
        state.initialize()
        if streaming:
            stream = StreamingWorker(state, threshold, settings.get("rerank", True),
                                     accelerated=server.cuda)
        send({"ready": True, "backend": "cuda" if server.cuda else "cpu"})
        while line := sys.stdin.buffer.readline(65537):
            if len(line) > 65536 or not line.endswith(b"\n"):
                break
            request = json.loads(line)
            if not server.is_running():
                break
            if stream:
                stream.submit(request)
            else:
                send(answer(state, request, threshold, settings.get("rerank", True)))
            del request, line
    finally:
        if stream:
            stream.close()
        server.stop()


if __name__ == "__main__":
    main()
