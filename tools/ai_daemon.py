#!/usr/bin/env python3
"""Persistent local AI continuation inference & L1/L2 personal memory daemon.

Serves HTTP on 127.0.0.1:18181 for 有下文 AI 输入法 using pure Python stdlib.
Supervises its own loopback llama-server with serialized GPU access,
latest-req_id stale-request skipping, 30s LRU caching, and zero-leak /record filtering.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import gc
import hashlib
import http.client
import json
import math
import os
import re
import signal
import socket
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Iterator

if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes
else:
    import fcntl

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import chinese_words as cw  # noqa: E402
import ai_resources  # noqa: E402
import redaction as ce  # noqa: E402
from decoder import CompletionDecoder, direct_suffix_overlap, trim_suffix_overlap  # noqa: E402
from identifier_index import IdentifierIndex  # noqa: E402
from pinyin_dict import PinyinMatcher, normalize_pinyin  # noqa: E402
from retriever import PersonalMemory, has_meaningful_prefix, strip_list_marker  # noqa: E402

ROOT = TOOLS_DIR.parent
DEFAULT_MODEL = ROOT / "models" / "Qwen3-1.7B-Base.Q4_K_M.gguf"
DEFAULT_LIGHT_MODEL = ROOT / "models" / "Qwen3-0.6B-Base.Q4_K_M.gguf"
DEFAULT_CORPUS = None if ai_resources.BUNDLED else ROOT / "data" / "corpus.jsonl"
DEFAULT_HISTORY = ai_resources.SUPPORT / "ai_history.jsonl"
DEFAULT_BIND_HOST = "127.0.0.1"
DEFAULT_PORT = 18181
DEFAULT_LLAMA_PORT = 18180
DEFAULT_THRESHOLD = 0.20
# Keep the offline phrase replay on the same decoding settings as the IME.
DEFAULT_DECODER_CFG = {
    "heal_tokens": True,
    "beam_width": 2,
    "n_predict": 10,
    "stop": ("\n",),
    "early_exit_prob": 0.03,
    "ext_bar": 0.25,
    "ngram_weight": 0.25,
    "fast_dominance": True,
    "dominance_prob": 0.42,
    "dominance_ratio": 2.5,
    "id_slot": 0,
}
DEFAULT_IDLE_UNLOAD_SEC = 900.0
CACHE_TTL_SEC = 30.0
CACHE_MAX_SIZE = 256
MAX_RECORD_UTF16 = 4096
MAX_RECORD_BODY_BYTES = 65536
MAX_PREDICT_BODY_BYTES = 65536
HAN_RE = re.compile(r"[\u4e00-\u9fff]")

_HISTORY_LOCKS_GUARD = threading.Lock()
_HISTORY_LOCKS: dict[str, threading.RLock] = {}
_HISTORY_LOCK_STATE = threading.local()
_PARTIAL_TAG_PREFIX_RE = re.compile(r"^[A-Z_]{1,12}>")
_PARTIAL_TAG_SUFFIX_RE = re.compile(r"<[A-Z_]{0,12}$")

BUNDLE_APP_MAP: list[tuple[str, str, str]] = [
    ("com.tencent.xinwechat", "WeChat", "wechat"),
    ("com.apple.mobilephone", "Phone", "phone"),
    ("com.todesktop.230313mzl4w4u92", "Cursor", "cursor"),
    ("com.microsoft.vscode", "VSCode", "vscode"),
    ("com.google.antigravity", "Antigravity", "antigravity"),
    ("com.apple.dt.xcode", "Xcode", "xcode"),
    ("com.apple.terminal", "Terminal", "terminal"),
    ("com.googlecode.iterm2", "iTerm2", "iterm2"),
    ("dev.warp.warp-stable", "Warp", "warp"),
    ("net.kovidgoyal.kitty", "Kitty", "kitty"),
    ("com.apple.safari", "Safari", "safari"),
    ("com.google.chrome", "Chrome", "chrome"),
    ("com.microsoft.edgemac", "Edge", "edge"),
    ("company.thebrowser.browser", "Arc", "arc"),
    ("com.apple.notes", "Notes", "notes"),
    ("com.apple.mail", "Mail", "mail"),
    ("md.obsidian", "Obsidian", "obsidian"),
    ("notion.id", "Notion", "notion"),
    ("com.tinyspeck.slackmacgap", "Slack", "slack"),
    ("com.hnc.discord", "Discord", "discord"),
    ("ru.keepcoder.telegram", "Telegram", "telegram"),
    ("com.apple.mobilesms", "Messages", "messages"),
    ("com.electron.lark", "Feishu", "feishu"),
    ("com.bytedance.feishu", "Feishu", "feishu"),
    ("com.openai.codex", "Codex", "codex"),
    ("ai.opencode", "OpenCode", "opencode"),
]

def resolve_app_info(app_or_bundle: str) -> tuple[str, str]:
    """Map macOS bundle ID or app name to (display_app_label, normalized_source)."""
    raw = (app_or_bundle or "").strip()
    if not raw:
        return "App", "app"
    low = raw.lower()
    for needle, label, src in BUNDLE_APP_MAP:
        if low == needle or needle in low:
            return label, src
    # Heuristic substring matching for custom/beta bundle IDs
    for key, label in (
        ("antigravity", "Antigravity"),
        ("wechat", "WeChat"),
        ("weixin", "WeChat"),
        ("cursor", "Cursor"),
        ("vscode", "VSCode"),
        ("codex", "Codex"),
        ("opencode", "OpenCode"),
        ("xcode", "Xcode"),
        ("terminal", "Terminal"),
        ("iterm", "iTerm2"),
        ("safari", "Safari"),
        ("chrome", "Chrome"),
        ("notes", "Notes"),
        ("mail", "Mail"),
        ("obsidian", "Obsidian"),
        ("notion", "Notion"),
        ("slack", "Slack"),
        ("feishu", "Feishu"),
    ):
        if key in low:
            return label, key
    if "." in raw:
        tail = raw.rsplit(".", 1)[-1].strip()
        if tail and len(tail) <= 24:
            return tail, tail.lower()
    return raw[:24], low[:24]


def find_sensitive_leaks(text: str) -> list[str]:
    """Check whether text contains any secret/PII pattern via the shared redaction registry."""
    leaks = ce.find_leaks(text)
    if any(tag in text for tag in ce.PLACEHOLDERS):
        leaks.append("placeholder")
    return leaks


def _batch_contains_credential(entries: list[str]) -> bool:
    """Detect a key/value split at a line break or inside a punctuation-delimited value."""
    return len(entries) > 1 and any(ce.SECRET_RE.search(sep.join(entries)) for sep in ("\n", ""))


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _safe_head(text: str, max_chars: int) -> str:
    """Slice from the front without leaving a half-cut placeholder tag like `<SEC`."""
    if len(text) <= max_chars:
        return text
    s = text[:max_chars]
    return _PARTIAL_TAG_SUFFIX_RE.sub("", s)


def _safe_tail(text: str, max_chars: int) -> str:
    """Slice from the end without leaving a half-cut placeholder tag like `ECRET>`."""
    if len(text) <= max_chars:
        return text
    s = text[-max_chars:]
    return _PARTIAL_TAG_PREFIX_RE.sub("", s)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    total = 0
    while total < len(data):
        written = os.write(fd, view[total:])
        if written <= 0:
            raise OSError("short_write")
        total += written


def _get_history_rlock(path: Path) -> tuple[str, threading.RLock]:
    key = os.path.normcase(str(path.resolve()))
    with _HISTORY_LOCKS_GUARD:
        lock = _HISTORY_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _HISTORY_LOCKS[key] = lock
    return key, lock


def _private_file(fd: int) -> None:
    # Windows files inherit the per-user directory's ACL. chmod on Windows
    # only toggles the read-only attribute, it cannot grant POSIX permissions.
    if os.name != "nt":
        os.fchmod(fd, 0o600)


def _lock_sibling(fd: int, acquire: bool) -> None:
    if os.name == "nt":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK if acquire else msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX if acquire else fcntl.LOCK_UN)


def _open_for_scrub(path: Path) -> int:
    if os.name != "nt":
        return os.open(path, os.O_RDONLY)
    # Keep the old file readable across ReplaceFileW so the residual-write
    # drain below works on NTFS as well. The CRT defaults exclude SHARE_DELETE.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    handle = create(str(path), 0x80000000, 1 | 2 | 4, None, 3, 0x80, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(wintypes.HANDLE(handle))
        raise


def _replace_history(src: Path, dst: Path) -> None:
    if os.name != "nt":
        os.replace(src, dst)
        return
    # MoveFileEx (os.replace) cannot overwrite a file held open by the
    # drain reader. ReplaceFile also preserves the destination's Windows ACL.
    replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
    replace.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
                        wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID)
    replace.restype = wintypes.BOOL
    if not replace(str(dst), str(src), None, 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())


@contextlib.contextmanager
def _history_file_lock(path: Path) -> Iterator[None]:
    """Reentrant per-path sibling lockfile mutex (prevents cross-process races & same-thread deadlocks)."""
    key, rlock = _get_history_rlock(path)
    with rlock:
        depths: dict[str, int] = getattr(_HISTORY_LOCK_STATE, "depths", {})
        fds: dict[str, int] = getattr(_HISTORY_LOCK_STATE, "fds", {})
        _HISTORY_LOCK_STATE.depths = depths
        _HISTORY_LOCK_STATE.fds = fds
        depth = depths.get(key, 0)
        if depth == 0:
            path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = path.with_name(f".{path.name}.lock")
            lfd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                _private_file(lfd)
                _lock_sibling(lfd, True)
            except BaseException:
                os.close(lfd)
                raise
            fds[key] = lfd
        depths[key] = depth + 1
        try:
            yield
        finally:
            new_depth = depths.get(key, 1) - 1
            if new_depth <= 0:
                depths.pop(key, None)
                lfd = fds.pop(key, None)
                if lfd is not None:
                    try:
                        _lock_sibling(lfd, False)
                    finally:
                        os.close(lfd)
            else:
                depths[key] = new_depth


def _redact_with_hex(text: str) -> str:
    red = ce.redact(text)
    return re.sub(r"\b[0-9a-fA-F]{10,}\b", "<HEX>", red)


def _sanitize_text_fail_closed(text: str) -> str:
    """Redact the entire multi-line string FIRST; drop whole context if any residual leak remains."""
    if not text:
        return ""
    red = _redact_with_hex(text)
    if ce.find_leaks(red):
        return ""
    return red


def _sanitize_request_context(
    raw_in_msg: str,
    raw_prefix: str,
    raw_suffix: str,
    comp_probe: str = "",
    raw_pinyin: str = "",
) -> tuple[bool, str, str, str]:
    """Sanitize `in_msg`, `prefix`, and `suffix` across newline & cursor boundaries (V2).

    Returns `(blocked, safe_in_msg, safe_prefix, safe_suffix)`.
    Fails closed (`blocked=True`) whenever a secret spans `in_msg\\nprefix` or
    `prefix[+comp_probe]suffix`, or when any residual leak remains after redaction.
    """
    if find_sensitive_leaks(raw_prefix):
        return True, "", "", ""
    red_in_alone = _redact_with_hex(raw_in_msg) if raw_in_msg else ""
    red_pre_alone = _redact_with_hex(raw_prefix) if raw_prefix else ""
    red_suf_alone = _redact_with_hex(raw_suffix) if raw_suffix else ""
    joined_pre = f"{raw_in_msg}\n{raw_prefix}" if raw_in_msg else raw_prefix
    red_pre = _redact_with_hex(joined_pre)
    if ce.find_leaks(red_pre):
        return True, "", "", ""
    expected_pre = f"{red_in_alone}\n{red_pre_alone}" if raw_in_msg else red_pre_alone
    if red_pre != expected_pre:
        # Secret spanned across the `in_msg\nprefix` boundary -> block active cursor context.
        return True, "", "", ""
    if ce.find_leaks(red_in_alone):
        red_in_alone = ""

    if raw_suffix:
        joined_full = f"{joined_pre}{raw_suffix}"
        red_full = _redact_with_hex(joined_full)
        if ce.find_leaks(red_full) or red_full != f"{red_pre}{red_suf_alone}":
            return True, "", "", ""

    # Either form of the marked text can complete a credential, even at end of line.
    for marked in dict.fromkeys((comp_probe, raw_pinyin)):
        if not marked:
            continue
        red_comp = _redact_with_hex(f"{joined_pre}{marked}{raw_suffix}")
        if ce.find_leaks(red_comp) or red_comp != f"{red_pre}{marked}{red_suf_alone}":
            return True, "", "", ""
    if red_suf_alone and ce.find_leaks(red_suf_alone):
        red_suf_alone = ""

    safe_in = _safe_tail(red_in_alone, 600)
    safe_suf = _safe_head(red_suf_alone, 300)
    return False, safe_in, red_pre_alone, safe_suf


def _filter_history_lines(raw_bytes: bytes) -> tuple[list[str], int]:
    kept_lines: list[str] = []
    dropped = 0
    for raw in raw_bytes.decode("utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            dropped += 1
            continue
        if not isinstance(obj, dict) or not obj.get("text"):
            dropped += 1
            continue
        if find_sensitive_leaks(str(obj.get("text", ""))):
            dropped += 1
            continue
        kept_lines.append(json.dumps(obj, ensure_ascii=False))
    return kept_lines, dropped


def scrub_history_file(path: Path) -> tuple[int, int]:
    """Atomically scrub sensitive lines under sibling lock with residual-inode drain.

    Returns `(kept_count, dropped_count)`.
    """
    with _history_file_lock(path):
        if not path.exists():
            return 0, 0
        orig_fd = _open_for_scrub(path)
        try:
            chunks: list[bytes] = []
            while True:
                b = os.read(orig_fd, 65536)
                if not b:
                    break
                chunks.append(b)
            kept_lines, dropped = _filter_history_lines(b"".join(chunks))

            tmp_fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.scrub.")
            tmp = Path(tmp_name)
            try:
                try:
                    _private_file(tmp_fd)
                    if kept_lines:
                        _write_all(tmp_fd, ("\n".join(kept_lines) + "\n").encode("utf-8"))
                finally:
                    os.close(tmp_fd)
                _replace_history(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)

            # Drain any records appended to the old file between read and replacement.
            res_chunks: list[bytes] = []
            while True:
                b = os.read(orig_fd, 65536)
                if not b:
                    break
                res_chunks.append(b)
            if res_chunks:
                res_kept, res_dropped = _filter_history_lines(b"".join(res_chunks))
                dropped += res_dropped
                if res_kept:
                    app_fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                    try:
                        _private_file(app_fd)
                        _write_all(app_fd, ("\n".join(res_kept) + "\n").encode("utf-8"))
                    finally:
                        os.close(app_fd)
                    kept_lines.extend(res_kept)
        finally:
            os.close(orig_fd)
    return len(kept_lines), dropped


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def load_jsonl_safe(path: Path | None) -> list[dict]:
    if path is None or not path.exists():
        return []
    out: list[dict] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict) and obj.get("text"):
                        out.append(obj)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return out


def select_auto_model_path() -> Path:
    """Select Qwen3-1.7B-Base when RAM >= 20 GB, else Qwen3-0.6B-Base if present."""
    mem_gb = 0.0
    try:
        if os.name == "nt":
            kib = ctypes.c_ulonglong()
            if ctypes.WinDLL("kernel32").GetPhysicallyInstalledSystemMemory(ctypes.byref(kib)):
                mem_gb = kib.value / (1024 ** 2)
        else:
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=2)
            if out.returncode == 0 and out.stdout.strip().isdigit():
                mem_gb = int(out.stdout.strip()) / (1024 ** 3)
    except Exception:
        mem_gb = 0.0
    if mem_gb >= 20.0 and DEFAULT_MODEL.exists():
        return DEFAULT_MODEL
    if DEFAULT_LIGHT_MODEL.exists():
        return DEFAULT_LIGHT_MODEL
    return DEFAULT_MODEL


class LlamaStartupError(RuntimeError):
    """A verified server process exited or timed out before becoming ready."""


class LocalLlamaServer:
    """Supervised llama-server bound strictly to 127.0.0.1."""

    def __init__(
        self,
        model_path: Path,
        port: int = DEFAULT_LLAMA_PORT,
        ctx_size: int = 2048,
        n_parallel: int = 2,
        n_threads: int = 2,
        flash_attn: str = "on",
        n_gpu_layers: int = 99,
        seed: int = 42,
        log_path: Path | None = None,
        api_key: str | None = None,
    ):
        self.model_path = Path(model_path)
        self.api_key = api_key
        self.port = int(port)
        self.cfg = {
            "ctx_size": int(ctx_size),
            "n_parallel": int(n_parallel),
            "n_threads": int(n_threads),
            "flash_attn": str(flash_attn),
            "n_gpu_layers": int(n_gpu_layers),
            "seed": int(seed),
            "port": int(port),
        }
        self.log_path = log_path
        self.proc: subprocess.Popen | None = None
        self._log_fp = None
        self._lock = threading.Lock()

    def is_healthy(self, timeout: float = 1.0) -> bool:
        try:
            with contextlib.closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)) as conn:
                headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
                conn.request("GET", "/health", headers=headers)
                response = conn.getresponse()
                return response.status == 200 and json.loads(response.read()).get("status") == "ok"
        except Exception:
            return False

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, wait_timeout: float = 120.0) -> None:
        with self._lock:
            if self.proc is not None and self.proc.poll() is None and self.is_healthy(0.5):
                return
            self._stop_locked()
            if not self.model_path.exists():
                raise FileNotFoundError(f"Model file not found: {self.model_path}")
            if self.log_path is not None:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                self._log_fp = open(self.log_path, "a", encoding="utf-8")
                out = self._log_fp
            else:
                out = subprocess.DEVNULL
            cmd = [
                ai_resources.verified_engine(self.model_path),
                "-m", str(self.model_path),
                "--host", "127.0.0.1",
                "--port", str(self.port),
                "-c", str(self.cfg["ctx_size"]),
                "-ngl", str(self.cfg["n_gpu_layers"]),
                "-np", str(self.cfg["n_parallel"]),
                "-t", str(self.cfg["n_threads"]),
                "--flash-attn", str(self.cfg["flash_attn"]),
                "--cache-ram", "0",
                "--no-cache-idle-slots",
                "--seed", str(self.cfg["seed"]),
                "--no-webui",
            ]
            if self.cfg["n_gpu_layers"] == 0 and sys.platform == "darwin":
                # Explicit CPU mode must not submit any compute to Metal.
                cmd.extend(["--device", "none"])
            options = {}
            if self.api_key:
                # Keep the temporary key out of command lines and ignore ambient
                # llama.cpp settings that could enable logging or external RPC.
                options["env"] = {k: v for k, v in os.environ.items()
                                  if not k.upper().startswith(("LLAMA_", "GGML_"))}
                options["env"]["LLAMA_API_KEY"] = self.api_key
                cmd.append("--no-slots")
            if os.name == "nt":
                options["creationflags"] = subprocess.CREATE_NO_WINDOW
            self.proc = self._launch(cmd, out, **options)

        self._wait_ready(wait_timeout)

    def _wait_ready(self, wait_timeout: float) -> None:
        deadline = time.monotonic() + wait_timeout
        while time.monotonic() < deadline:
            if self.proc is None or self.proc.poll() is not None:
                rc = self.proc.returncode if self.proc else -1
                raise LlamaStartupError(f"llama-server exited early (code {rc})")
            if self.is_healthy(0.15 if os.name == "nt" else 1.0):
                # /health is unauthenticated in llama.cpp. Do not accept a
                # foreign server on a colliding local port.
                if self.api_key and not self._authenticated_peer():
                    self.stop()
                    raise LlamaStartupError("Unexpected llama-server on private loopback port")
                if self.proc is not None and self.proc.poll() is None:
                    return
            time.sleep(0.05 if os.name == "nt" else 0.25)
        self.stop()
        raise LlamaStartupError(f"llama-server did not become healthy in {wait_timeout}s")

    def _authenticated_peer(self) -> bool:
        try:
            with contextlib.closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)) as conn:
                conn.request("GET", "/v1/models")
                response = conn.getresponse()
                response.read()
                if response.status != 401:
                    return False
                conn.request("GET", "/v1/models", headers={"Authorization": f"Bearer {self.api_key}"})
                response = conn.getresponse()
                response.read()
                return response.status == 200
        except (OSError, http.client.HTTPException):
            return False

    def _launch(self, cmd: list[str], out, **options) -> subprocess.Popen:
        return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, **options)

    def _stop_locked(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.send_signal(signal.SIGTERM)
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
            except ProcessLookupError:
                pass
        self.proc = None
        if self._log_fp is not None:
            try:
                self._log_fp.close()
            except OSError:
                pass
            self._log_fp = None

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()


class _LRUCache:
    """Thread-safe TTL LRU cache for recent /predict responses."""

    def __init__(self, max_size: int = CACHE_MAX_SIZE, ttl_sec: float = CACHE_TTL_SEC):
        self.max_size = max_size
        self.ttl_sec = ttl_sec
        self._data: collections.OrderedDict[str, tuple[float, dict]] = collections.OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> dict | None:
        now = time.monotonic()
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return None
            ts, val = item
            if now - ts > self.ttl_sec:
                del self._data[key]
                return None
            self._data.move_to_end(key)
            return dict(val)

    def put(self, key: str, val: dict) -> None:
        now = time.monotonic()
        with self._lock:
            self._data[key] = (now, dict(val))
            self._data.move_to_end(key)
            while len(self._data) > self.max_size:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


class DaemonState:
    """Core inference, memory, redaction, cancellation, and caching coordinator."""

    def __init__(
        self,
        model_path: Path = DEFAULT_MODEL,
        corpus_path: Path | None = DEFAULT_CORPUS,
        history_path: Path | None = DEFAULT_HISTORY,
        default_threshold: float = DEFAULT_THRESHOLD,
        llama_server: LocalLlamaServer | None = None,
        decoder_factory: Callable | None = None,
        vocab_loader: Callable | None = None,
        pinyin_matcher: PinyinMatcher | None = None,
        decoder_cfg: dict | None = None,
        idle_unload_sec: float = DEFAULT_IDLE_UNLOAD_SEC,
        parallel_rerank: bool = False,
    ):
        self.model_path = Path(model_path)
        self.model_name = self._derive_model_name(self.model_path)
        self.corpus_path = Path(corpus_path) if corpus_path else None
        self.history_path = Path(history_path) if history_path else None
        self.default_threshold = float(default_threshold)
        self.llama_server = llama_server
        self.idle_unload_sec = max(0.0, float(idle_unload_sec))
        self._last_activity = time.monotonic()
        self._sleeping = False
        self._waking = False
        self._booting = False
        self._wake_lock = threading.Lock()
        self._decoder_factory = decoder_factory
        # Truncation and Shift+Tab must consult the same dictionary, including
        # when the Windows worker or a test supplies a custom vocabulary.
        self._seg_vocab = vocab_loader() if vocab_loader else cw.load_vocab()
        self._decoder_cfg = {**DEFAULT_DECODER_CFG, "phrase_vocab": self._seg_vocab, **(decoder_cfg or {})}

        self._ready = False
        self._ready_lock = threading.Lock()
        self._gpu_lock = threading.Lock()
        # The Windows broker owns the server lifetime and reserves a separate
        # llama.cpp slot for short ranking probes. Other callers stay serialized.
        self._parallel_rerank = (parallel_rerank and
                                 (getattr(llama_server, "cfg", {}) or {}).get("n_parallel", 1) >= 2)
        self._rank_lock = threading.Lock() if self._parallel_rerank else self._gpu_lock
        self._mem_lock = threading.Lock()
        self._record_io_lock = threading.Lock()
        self._latest_req_lock = threading.Lock()
        self._latest_req_by_session: dict[str, int] = {}
        self._latest_rerank_req_by_session: dict[str, int] = {}
        self._cache = _LRUCache()
        self._step1_cache = _LRUCache(max_size=128, ttl_sec=30.0)
        self._inference_cache = _LRUCache(max_size=48, ttl_sec=5.0)
        if self._parallel_rerank:
            self._decoder_cfg["inference_cache"] = self._inference_cache

        self._pinyin = pinyin_matcher if pinyin_matcher is not None else PinyinMatcher()

        # Seed corpus + live user history — re-screen EVERY row against current rules (R4).
        seed_rows = [r for r in load_jsonl_safe(self.corpus_path) if not find_sensitive_leaks(str(r.get("text", "")))]
        raw_live_rows = load_jsonl_safe(self.history_path)
        max_live_seq = len(raw_live_rows)
        live_rows: list[dict] = []
        for r in raw_live_rows:
            rid = str(r.get("id", ""))
            m_seq = re.match(r"^live-(\d+)$", rid)
            if m_seq:
                max_live_seq = max(max_live_seq, int(m_seq.group(1)))
            if not find_sensitive_leaks(str(r.get("text", ""))):
                live_rows.append(r)
        self._corpus_records: list[dict] = list(seed_rows) + list(live_rows)
        self._live_history_count = len(live_rows)
        self._record_seq = max_live_seq
        self._mem_version = 0
        self._last_persisted_text: dict[str, str] = {}
        self._last_ts_ns = 0
        self._memory = PersonalMemory(self._corpus_records)
        self._ident_index = IdentifierIndex(self._corpus_records)

        # Rolling in-memory recent sentences per session for short-range context (never persisted if sensitive).
        self._session_history: dict[str, collections.deque[str]] = collections.defaultdict(
            lambda: collections.deque(maxlen=4)
        )
        self._decoder: CompletionDecoder | None = None

    @staticmethod
    def _derive_model_name(path: Path) -> str:
        stem = path.name
        for suf in (".gguf", ".Q4_K_M", ".Q8_0", ".Q4_0", ".Q5_K_M"):
            if stem.endswith(suf):
                stem = stem[: -len(suf)]
        return stem or "Qwen3-1.7B-Base"

    def initialize(self, start_llama: bool = True) -> None:
        if start_llama and self.llama_server is not None:
            with self._wake_lock:
                self._booting = True
            try:
                self.llama_server.start(wait_timeout=120.0)
            finally:
                with self._wake_lock:
                    self._booting = False
        # Build CompletionDecoder OUTSIDE _ready_lock so lock-free IdentifierIndex hits never block on cold boot (P3.2).
        if self._decoder_factory is not None:
            built_dec = self._decoder_factory(self.llama_server, self._decoder_cfg, self.model_path)
        else:
            built_dec = CompletionDecoder(
                self.llama_server,
                self._decoder_cfg,
                model_path=self.model_path if self.model_path.exists() else None,
            )
        if self._parallel_rerank and hasattr(built_dec, "get_fim_special_ids"):
            # One-time token lookup before two slots can request FIM together.
            built_dec.get_fim_special_ids()
        with self._ready_lock:
            self._decoder = built_dec
            self._last_activity = time.monotonic()
            self._sleeping = False
            self._ready = True
        gc.collect()

    def touch_activity(self) -> None:
        self._last_activity = time.monotonic()

    def _ensure_awake_async(self) -> bool:
        """Return True if llama-server is currently ready; trigger non-blocking wake if sleeping.

        Never kills/restarts a server that is already booting (`_booting`) or waking (`_waking`).
        """
        self.touch_activity()
        if self.llama_server is None:
            return self.is_ready()
        if not self._sleeping and self.is_ready():
            return True
        with self._wake_lock:
            if self._booting or self._waking:
                return False
            # If the child process is already alive while not yet marked ready, let boot finish.
            if self.llama_server.is_running() and not self._sleeping:
                return False
            self._waking = True

        def _wake():
            try:
                assert self.llama_server is not None
                self.llama_server.start(wait_timeout=120.0)
                self._sleeping = False
                self._last_activity = time.monotonic()
                sys.stderr.write("[ai_daemon] woke llama-server from idle sleep\n")
                sys.stderr.flush()
            except Exception as exc:
                sys.stderr.write(f"[ai_daemon] wake failed: {exc}\n")
                sys.stderr.flush()
            finally:
                with self._wake_lock:
                    self._waking = False

        threading.Thread(target=_wake, daemon=True).start()
        return False

    def maybe_idle_unload(self) -> bool:
        """Unload llama-server when idle >= idle_unload_sec to free ~1 GB unified memory."""
        if self.idle_unload_sec <= 0.0 or self.llama_server is None:
            return False
        if self._sleeping or not self.llama_server.is_running():
            return False
        if (time.monotonic() - self._last_activity) < self.idle_unload_sec:
            return False
        if not self._gpu_lock.acquire(blocking=False):
            return False
        try:
            if (time.monotonic() - self._last_activity) >= self.idle_unload_sec:
                self.llama_server.stop()
                self._sleeping = True
                gc.collect()
                sys.stderr.write(
                    f"[ai_daemon] unloaded llama-server after {self.idle_unload_sec:.0f}s idle\n"
                )
                sys.stderr.flush()
                return True
        finally:
            self._gpu_lock.release()
        return False

    def is_ready(self) -> bool:
        with self._ready_lock:
            ready = self._ready
        if not ready:
            return False
        if self._sleeping:
            return False
        if self.llama_server is not None and self.llama_server.proc is not None:
            return self.llama_server.proc.poll() is None
        return True

    def health_payload(self) -> dict:
        with self._mem_lock:
            h_count = self._live_history_count
            total_sents = self._memory.sentence_count
        return {
            "status": "ok",
            "ready": self.is_ready(),
            "sleeping": self._sleeping,
            "model": self.model_name,
            "threshold": self.default_threshold,
            "history_count": h_count,
            "indexed_sentences": total_sents,
        }

    def _next_monotonic_iso(self) -> str:
        now_ns = time.time_ns()
        if now_ns <= self._last_ts_ns:
            now_ns = self._last_ts_ns + 1_000
        self._last_ts_ns = now_ns
        sec, rem_ns = divmod(now_ns, 1_000_000_000)
        dt = datetime.fromtimestamp(sec, tz=timezone.utc)
        return f"{dt.strftime('%Y-%m-%dT%H:%M:%S')}.{rem_ns:09d}Z"

    def _compute_first_word(self, text: str) -> str:
        if not text:
            return ""
        # Leading ASCII whitespace + first token/word if present
        lead_ws_len = len(text) - len(text.lstrip(" "))
        lead_ws = text[:lead_ws_len]
        core = text[lead_ws_len:]
        if not core:
            return text
        words = cw.segment_words(core, self._seg_vocab)
        if not words:
            return text[:1]
        return lead_ws + words[0]

    def supersede_pending(self, app: str, session: str, req_id: int) -> None:
        """A new keystroke invalidates queued work in both local inference slots."""
        _, source = resolve_app_info(app)
        key = f"{source}:{session}"
        self._register_req_id(key, req_id)
        self._register_rerank_req_id(key, req_id)

    def _register_req_id(self, session_key: str, req_id: int) -> None:
        if req_id <= 0:
            return
        with self._latest_req_lock:
            prev = self._latest_req_by_session.get(session_key, -1)
            if req_id > prev:
                self._latest_req_by_session[session_key] = req_id
                # Bound memory if many ephemeral session IDs are seen.
                if len(self._latest_req_by_session) > 512:
                    oldest_key = next(iter(self._latest_req_by_session))
                    if oldest_key != session_key:
                        del self._latest_req_by_session[oldest_key]

    def _is_stale(self, session_key: str, req_id: int) -> bool:
        if req_id <= 0:
            return False
        with self._latest_req_lock:
            return req_id < self._latest_req_by_session.get(session_key, -1)

    def _cache_if_current(self, session_key: str, req_id: int, entries: dict[str, dict]) -> bool:
        # Serialize the final check and both potential warm writes with
        # registration of a newer keystroke. Keys are computed outside the lock.
        with self._latest_req_lock:
            if req_id > 0 and req_id < self._latest_req_by_session.get(session_key, -1):
                return False
            for key, value in entries.items():
                self._cache.put(key, value)
            return True

    def _register_rerank_req_id(self, session_key: str, req_id: int) -> None:
        if req_id <= 0:
            return
        with self._latest_req_lock:
            prev = self._latest_rerank_req_by_session.get(session_key, -1)
            if req_id > prev:
                self._latest_rerank_req_by_session[session_key] = req_id
                if len(self._latest_rerank_req_by_session) > 512:
                    oldest_key = next(iter(self._latest_rerank_req_by_session))
                    if oldest_key != session_key:
                        del self._latest_rerank_req_by_session[oldest_key]

    def _is_rerank_stale(self, session_key: str, req_id: int) -> bool:
        if req_id <= 0:
            return False
        with self._latest_req_lock:
            return req_id < self._latest_rerank_req_by_session.get(session_key, -1)

    def record(self, payload: dict) -> dict:
        text = str(payload.get("text", "") or "").strip()
        full_paragraph = str(payload.get("full_paragraph", "") or "").strip()
        raw_sentences = payload.get("sentences")
        sentences_in = (
            [str(s or "").strip() for s in raw_sentences if str(s or "").strip()]
            if isinstance(raw_sentences, list)
            else []
        )
        has_client_seq = "record_seq" in payload and payload.get("record_seq") is not None
        client_seq = int(payload.get("record_seq", 0) or 0) if has_client_seq else 0

        # Check UTF-16 budget atomically without truncating the front (C2).
        if (
            (full_paragraph and _utf16_len(full_paragraph) > MAX_RECORD_UTF16)
            or (text and _utf16_len(text) > MAX_RECORD_UTF16)
            or any(_utf16_len(s) > MAX_RECORD_UTF16 for s in sentences_in)
            or _utf16_len("".join(sentences_in)) > MAX_RECORD_UTF16
        ):
            return {
                "recorded": False,
                "reason": "too_long",
                "allow_history": False,
                "record_seq": client_seq,
            }

        # Check PII / secrets strictly in memory on `full_paragraph`, `text`, AND every item in `sentences` BEFORE persisting anything!
        if (
            (full_paragraph and find_sensitive_leaks(full_paragraph))
            or (text and find_sensitive_leaks(text))
            or any(find_sensitive_leaks(s) for s in sentences_in)
            # Legacy clients may split a key/value at punctuation and omit full_paragraph.
            or _batch_contains_credential(sentences_in)
        ):
            return {
                "recorded": False,
                "reason": "sensitive_dropped",
                "allow_history": False,
                "record_seq": client_seq,
            }

        app_raw = str(payload.get("app", "") or "")
        _label, source = resolve_app_info(app_raw)
        session = str(payload.get("session", "") or "default").strip() or "default"
        sess_key = f"{source}:{session}"
        accepted_tab = bool(payload.get("accepted_tab", False))

        # Determine sentences to persist: prefer non-empty `sentences` list, else fallback to `text`.
        to_persist_raw = sentences_in if sentences_in else ([text] if text else [])
        if not to_persist_raw:
            return {
                "recorded": False,
                "reason": "too_short",
                "allow_history": True,
                "record_seq": client_seq,
            }

        clean_to_persist = [
            s for s in to_persist_raw
            if len(s) >= 2 and (HAN_RE.search(s) or any(ch.isalnum() for ch in s))
        ]
        if not clean_to_persist:
            return {
                "recorded": False,
                "reason": "too_short" if all(len(s) < 2 for s in to_persist_raw) else "non_text",
                "allow_history": True,
                "record_seq": client_seq,
            }

        # Allocate monotonic IDs briefly under _mem_lock, but DO NOT commit _last_persisted_text
        # or in-memory indexes until the full UTF-8 chunk is durably written (C3).
        recs: list[dict] = []
        with self._mem_lock:
            last_text = self._last_persisted_text.get(sess_key, "")
            for s in clean_to_persist:
                if s == last_text:
                    continue
                self._record_seq += 1
                recs.append({
                    "id": f"live-{self._record_seq:06d}",
                    "source": source,
                    "session": session,
                    "ts": self._next_monotonic_iso(),
                    "text": s,
                    "accepted_tab": accepted_tab,
                })
                last_text = s
            if not recs:
                return {
                    "recorded": False,
                    "reason": "duplicate",
                    "allow_history": True,
                    "record_seq": client_seq,
                    "history_count": self._live_history_count,
                }

        # Perform disk append under dedicated _record_io_lock + sibling lockfile OUTSIDE _mem_lock
        # so /predict never stalls on I/O and out-of-order concurrent writers stay safe (R8/C3).
        if self.history_path is not None:
            chunk = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs).encode("utf-8")
            with self._record_io_lock, _history_file_lock(self.history_path):
                fd = os.open(self.history_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                try:
                    _private_file(fd)
                    prev_size = os.fstat(fd).st_size
                    # Roll back only an attempted append, never a failed metadata operation.
                    try:
                        _write_all(fd, chunk)
                    except BaseException:
                        os.ftruncate(fd, prev_size)
                        raise
                finally:
                    os.close(fd)

        # Commit dedup state + increment in-memory indexes only after durable write succeeds.
        need_rebuild = False
        snap_len = 0
        with self._mem_lock:
            self._last_persisted_text[sess_key] = last_text
            for rec in recs:
                self._corpus_records.append(rec)
                self._live_history_count += 1
                self._session_history[sess_key].append(rec["text"])
                self._ident_index.add_record(rec)
                if self._memory.append_record(rec) == -1:
                    need_rebuild = True
            self._mem_version += 1
            hist_count = self._live_history_count
            self._cache.clear()
            self._step1_cache.clear()
            self._inference_cache.clear()
            if need_rebuild:
                snap_records = list(self._corpus_records)
                snap_len = len(snap_records)
        if need_rebuild:
            rebuilt = PersonalMemory(snap_records)
            with self._mem_lock:
                # Merge any records appended while `PersonalMemory(snap_records)` ran outside `_mem_lock`!
                if len(self._corpus_records) > snap_len:
                    tail_recs = list(self._corpus_records[snap_len:])
                    merged_ok = True
                    for tr in tail_recs:
                        if rebuilt.append_record(tr) == -1:
                            merged_ok = False
                            break
                    if not merged_ok:
                        rebuilt = PersonalMemory(list(self._corpus_records))
                self._memory = rebuilt
                self._mem_version += 1
                self._cache.clear()
                self._step1_cache.clear()
                self._inference_cache.clear()

        return {
            "recorded": True,
            "history_count": hist_count,
            "allow_history": True,
            "record_seq": client_seq,
        }

    @staticmethod
    def _screen_history(items: list) -> list[str]:
        entries = [str(item or "").strip() for item in items]
        # Check before selecting the last four entries. An earlier entry may
        # contain the key or opening quote for a later, otherwise innocent value.
        if _batch_contains_credential(entries):
            return []
        return [s for s in entries[-4:] if s and not find_sensitive_leaks(s)]

    @staticmethod
    def _normalize_history(raw_hist, fallback_hist: list[str]) -> list[str]:
        # Never substitute fallback history for a non-empty, rejected client history.
        items = raw_hist if isinstance(raw_hist, list) and raw_hist else fallback_hist
        return [s[:200] for s in DaemonState._screen_history(items)]

    @staticmethod
    def _cache_key(
        source: str,
        session: str,
        history: list[str],
        in_msg: str,
        prefix: str,
        suffix: str = "",
        mem_version: int = 0,
    ) -> str:
        hist_sig = "\x1e".join(h[-80:] for h in history[-4:])
        if suffix:
            raw_key = f"v{mem_version}|{source}|{session}|{hist_sig}|{in_msg[-600:]}|{prefix}\x1f{suffix[:300]}"
        else:
            raw_key = f"v{mem_version}|{source}|{session}|{hist_sig}|{in_msg[-600:]}|{prefix}"
        return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

    @staticmethod
    def _normalize_suffix(raw: object) -> tuple[str, str]:
        """Sanitize full suffix string FIRST, then cap to 300 chars without splitting placeholders."""
        if not raw:
            return "", ""
        full_suf = _safe_head(_sanitize_text_fail_closed(str(raw)), 300)
        line_suf = full_suf.split("\r", 1)[0].split("\n", 1)[0]
        return full_suf, line_suf

    @staticmethod
    def _is_pure_han(text: str) -> bool:
        return bool(text) and all("\u4e00" <= ch <= "\u9fff" for ch in text)

    def _compute_composing_first_word(self, text: str, matched_head: str, *, finish_word: bool = False) -> str:
        if not text:
            return ""
        if matched_head and text.startswith(matched_head):
            if finish_word and len(matched_head) < len(text):
                # A cross-token abbreviation may end inside a word (重新启|动).
                end = 0
                for segment in cw.segment_words(text, self._seg_vocab):
                    end += len(segment)
                    if end >= len(matched_head):
                        return text[:end]
            return matched_head
        return self._compute_first_word(text)

    def _probe_step1_probs(
        self,
        prompt: str | list[int],
        n_probs: int = 256,
        id_slot: int | None = None,
    ) -> list[tuple[str, float]]:
        """Query top-N unmasked step-1 token probabilities at `prompt` with bounded top_k."""
        dec = self._decoder
        if dec is None:
            return []
        try:
            payload = {
                "prompt": prompt,
                "n_predict": 1,
                "temperature": 1.0,
                "top_k": int(n_probs),
                "top_p": 1.0,
                "min_p": 0.0,
                "n_probs": int(n_probs),
                "post_sampling_probs": True,
                "stop": dec.stop,
                "cache_prompt": True,
                "seed": dec.seed,
            }
            if id_slot is not None and hasattr(dec, "_transport_mode") and dec._transport_mode() == "http":  # noqa: SLF001
                srv_cfg = getattr(dec.server, "cfg", None) or {}
                if int(srv_cfg.get("n_parallel", 1)) >= 2:
                    payload["id_slot"] = int(id_slot)
            d = dec._raw_completion(payload)  # noqa: SLF001
        except Exception:
            return []
        cps = d.get("completion_probabilities", [])
        if not cps:
            return []
        cp0 = cps[0]
        entries = cp0.get("top_probs")
        from_lp = False
        if entries is None:
            entries = cp0.get("top_logprobs", [])
            from_lp = True
        if not entries:
            entries = [cp0]
            from_lp = "prob" not in cp0

        out: list[tuple[str, float]] = []
        seen: set[str] = set()
        for e in entries:
            tok_s = dec._tok_entry_str(e)  # noqa: SLF001
            if not tok_s or tok_s in seen or tok_s[0] in "\r\n":
                continue
            p = math.exp(e.get("logprob", float("-inf"))) if from_lp else float(e.get("prob", 0.0))
            if p <= 0.0:
                continue
            seen.add(tok_s)
            out.append((tok_s, p))
        out.sort(key=lambda x: x[1], reverse=True)
        return out

    def _get_step1_probs(
        self,
        prompt: str | list[int],
        cache_key: str,
        session_key: str,
        req_id: int,
        is_rerank: bool = False,
        n_probs: int = 256,
    ) -> list[tuple[str, float]] | None:
        """Fetch top-N step-1 probabilities from cache or under the corresponding slot lock.

        Slot 0 handles completions. Ranking probes use slot 1 and can
        keep FIM inputs in slot 2 to avoid evicting a long left context.
        """
        if self._parallel_rerank:
            # Identical first-token probes can be shared by prediction and
            # ranking, including FIM. Match the actual input and probability count.
            encoded = json.dumps(prompt, separators=(",", ":")).encode()
            cache_key = f"probe|{n_probs}|{hashlib.sha256(encoded).hexdigest()}"
        cached = self._step1_cache.get(cache_key)
        if cached is not None and "probs" in cached:
            return list(cached["probs"])

        stale_fn = self._is_rerank_stale if is_rerank else self._is_stale
        slot = 1 if is_rerank else 0
        if (self._parallel_rerank and is_rerank and isinstance(prompt, list) and
                self.llama_server.cfg.get("n_parallel", 1) >= 3):
            slot = 2
        with self._rank_lock if is_rerank else self._gpu_lock:
            if stale_fn(session_key, req_id):
                return None
            cached2 = self._step1_cache.get(cache_key)
            if cached2 is not None and "probs" in cached2:
                return list(cached2["probs"])
            probs = self._probe_step1_probs(prompt, n_probs=n_probs, id_slot=slot)
            if probs:
                self._step1_cache.put(cache_key, {"probs": probs})
            return probs

    def _rank_fim_probs(
        self, prompt: str, line_suffix: str, key: str, session_key: str, req_id: int,
    ) -> list[tuple[str, float]] | None:
        # Avoid two HTTP /tokenize calls on every letter after a successful
        # mid-line prefetch. Store only the short-lived probability table.
        if self._parallel_rerank:
            encoded = json.dumps([prompt, line_suffix], separators=(",", ":")).encode()
            key = "rank-fim|" + hashlib.sha256(encoded).hexdigest()
            hit = self._step1_cache.get(key)
            if hit is not None:
                return list(hit["probs"])
        builder = getattr(self._decoder, "build_fim_token_ids", None)
        ids = builder(prompt, line_suffix) if builder else None
        fim = ids if ids is not None else f"<|fim_prefix|>{prompt}<|fim_suffix|>{line_suffix}<|fim_middle|>"
        probs = self._get_step1_probs(
            prompt=fim, cache_key=f"rrfim{int(ids is not None)}|{key}",
            session_key=session_key, req_id=req_id, is_rerank=True, n_probs=256,
        )
        if self._parallel_rerank and probs:
            self._step1_cache.put(key, {"probs": probs})
        return probs

    def _recent_pinyin_head(
        self, prefix: str, raw_pinyin: str, history: list[str], session_history: list[str],
    ) -> str:
        """Resolve a repeated, unambiguous opening omitted from retrieval to avoid prompt duplication."""
        if len(raw_pinyin) < 3 or len(strip_list_marker(prefix).strip()) < 4 or not HAN_RE.search(prefix):
            return ""
        # Only count separate records already screened in this session at request
        # start. Client-supplied prompt history alone cannot supply evidence.
        heads = []
        for sentence in session_history:
            sentence = sentence[:200]
            if sentence not in history or prefix not in sentence:
                continue
            # A repeated prefix within one record cannot count as multiple votes.
            if sentence.count(prefix) > 1:
                return ""
            after = sentence.partition(prefix)[2]
            ok, n = self._pinyin.match_prefix(after, raw_pinyin)
            if ok and n:
                heads.append(after[:n])
        if len(heads) < 2 or len(set(heads)) != 1:
            return ""
        head = heads[0]
        if len(head) >= 3 or (len(head) == 2 and self._pinyin.is_full_pinyin_match(head, raw_pinyin)):
            return head
        return ""

    def _predict_composing(
        self,
        t0: float,
        req_id: int,
        session_key: str,
        source: str,
        app_label: str,
        session: str,
        history: list[str],
        session_history: list[str],
        in_msg: str,
        prefix: str,
        composing: dict,
        threshold: float,
        mem: PersonalMemory,
        now_iso: str,
        full_suffix: str = "",
        line_suffix: str = "",
        mem_version: int | None = None,
    ) -> dict:
        raw_input = str(composing.get("pinyin", "") or "").strip()
        raw_pinyin = normalize_pinyin(raw_input)
        converted_prefix = str(composing.get("converted_prefix", "") or "")
        preview = str(composing.get("preview", "") or "").strip()
        raw_cands = composing.get("candidates")
        rime_cands = [str(x).strip() for x in raw_cands[:5]] if isinstance(raw_cands, list) else []

        # Lock-free (<1ms) mixed Chinese-English code identifier completion with strict Mandarin
        # pinyin non-interference arbitration (does NOT acquire _gpu_lock).
        id_match = self._ident_index.match_composing(
            raw_input=raw_input,
            preview=preview,
            converted_prefix=converted_prefix,
            in_msg=in_msg[-600:],
            prefix=prefix,
            history=history[-4:],
            source=source,
            seg_vocab=self._seg_vocab,
            session_history=session_history,
            suffix=full_suffix,
        )
        if id_match is not None and id_match.score >= threshold:
            return {
                "show": True,
                "text": id_match.text,
                "first_word": id_match.first_word,
                "replace_composing": True,
                "matched_head": id_match.matched_head,
                "score": round(id_match.score, 4),
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "req_id": req_id,
                "source": "identifier",
            }

        # For normal Chinese composing predictions, keep `converted_prefix` appended to LLM context
        # and prepended back onto returned `text`/`first_word`/`matched_head`.
        eff_prefix = prefix + converted_prefix
        eff_preview = preview
        if converted_prefix and eff_preview.startswith(converted_prefix):
            eff_preview = eff_preview[len(converted_prefix):]

        if len(raw_pinyin) < 2:
            return {
                "show": False,
                "text": "",
                "first_word": "",
                "replace_composing": True,
                "matched_head": "",
                "score": 0.0,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "req_id": req_id,
            }

        case = {
            "id": f"live-comp-{req_id}",
            "msg_id": f"__live_comp_{req_id}__",
            "source": source,
            "app": app_label,
            "session": session,
            "ts": now_iso,
            "history": history[-4:],
            "in_msg": in_msg[-600:],
            "prefix": eff_prefix,
            "suffix": full_suffix,
        }
        examples = mem.retrieve(case, top_k=4, max_chars=280)
        prompt = mem.build_l1_prompt(case, examples)

        # Gather pinyin-consistent head candidates from:
        #   (a) Model step-1 top-256 probabilities (shared _step1_cache, filtered by PinyinMatcher)
        #   (b) Rime's preview & top-5 candidates (when pure Han and matching full/partial pinyin)
        #   (c) Causal L1 personal prefix/sentence matches starting with eff_prefix + matching raw_pinyin
        mem_ver = self._mem_version if mem_version is None else mem_version
        step1_prompt: str | list[int] = prompt
        used_bidirectional_fim = False
        if line_suffix.strip() and hasattr(self._decoder, "build_fim_token_ids"):
            fim_ids = self._decoder.build_fim_token_ids(prompt, full_suffix)
            if fim_ids is not None:
                step1_prompt = fim_ids
                used_bidirectional_fim = True
        fim_mode = "fim1" if used_bidirectional_fim else "fim0"
        step1_key = f"{fim_mode}|{self._cache_key(source, session, history, in_msg, eff_prefix, suffix=full_suffix, mem_version=mem_ver)}"
        step1 = self._get_step1_probs(
            prompt=step1_prompt,
            cache_key=step1_key,
            session_key=session_key,
            req_id=req_id,
            is_rerank=False,
            n_probs=256,
        )
        if step1 is None:
            return {
                "show": False,
                "text": "",
                "first_word": "",
                "replace_composing": True,
                "matched_head": "",
                "score": 0.0,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "req_id": req_id,
                "stale": True,
            }

        step1_map: dict[str, float] = {tok: p for tok, p in step1}
        # Map candidate head -> (head_str, matched_han_len, head_score, source_tag)
        head_pool: dict[str, tuple[str, int, float, str]] = {}

        def consider_head(text: str, prob_hint: float, src_tag: str) -> None:
            t = text.strip()
            if not t or not HAN_RE.search(t):
                return
            ok, hlen = self._pinyin.match_prefix(t, raw_pinyin)
            partial_only = False
            if not ok:
                ok_p, hlen_p = self._pinyin.is_partial_pinyin_prefix(t, raw_pinyin)
                if ok_p and hlen_p >= 1 and src_tag in ("rime_preview", "rime_cand"):
                    ok, hlen, partial_only = True, hlen_p, True
            if not ok or hlen <= 0:
                return
            # Score blends direct LLM step-1 probability with modest Rime/prefix tie-breaks
            base_s = prob_hint
            if src_tag == "rime_preview":
                is_full = self._pinyin.is_full_pinyin_match(t, raw_pinyin)
                if prob_hint >= 0.005:
                    base_s = prob_hint + (0.04 if is_full else 0.02)
                elif is_full or partial_only:
                    base_s = 0.03 if not partial_only else 0.025
                else:
                    # Abbreviated/unlikely Rime literal (e.g. 'brz' -> '不认账' with ~0 LLM prob): do not force!
                    base_s = 0.002
            elif src_tag == "rime_cand":
                is_full = self._pinyin.is_full_pinyin_match(t, raw_pinyin)
                if prob_hint >= 0.005:
                    base_s = prob_hint + (0.02 if is_full else 0.01)
                elif is_full or partial_only:
                    base_s = 0.015
                else:
                    base_s = 0.001
            elif src_tag == "llm_step1":
                if hlen >= 2:
                    base_s *= 1.35
            elif src_tag == "l1_exact":
                base_s = max(base_s, prob_hint)
            prev = head_pool.get(t)
            if prev is None or base_s > prev[2]:
                head_pool[t] = (t, hlen, base_s, src_tag)

        # (a) Model step-1 tokens consistent with raw_pinyin
        for tok, p in step1:
            consider_head(tok, p, "llm_step1")

        # Recent messages are excluded from examples. Use only the typed head
        # here; ordinary causal retrieval must justify the rest after the head.
        recent = "" if line_suffix.strip() else self._recent_pinyin_head(
            eff_prefix, raw_pinyin, history, session_history,
        )

        def rime_probability(word: str) -> float:
            direct = step1_map.get(word, 0.0)
            if direct:
                return direct
            # A token shared by competing readings (检查 in 检查仪 / 检查一)
            # says nothing about the disputed syllable. Keep explicit support.
            return sum(p for tok, p in step1 if tok.startswith(word) or (
                word.startswith(tok) and (word == recent or not recent.startswith(tok))
            ))

        # (b) Rime preview & top-5 candidates
        if eff_preview and self._is_pure_han(eff_preview):
            consider_head(eff_preview, rime_probability(eff_preview), "rime_preview")

        for rc in rime_cands:
            if rc and rc != eff_preview and self._is_pure_han(rc):
                consider_head(rc, rime_probability(rc), "rime_cand")

        # (c) Check causal L1 memory for exact eff_prefix + pinyin-matching continuations
        l1_candidates: list[tuple[str, float]] = []
        for ex in examples:
            idx = ex.find(eff_prefix) if eff_prefix else 0
            if idx < 0:
                continue
            after = ex[idx + len(eff_prefix) :].strip()
            if not after:
                continue
            ok, hlen = self._pinyin.match_prefix(after, raw_pinyin)
            if ok and hlen >= 1 and len(after) > hlen:
                head_tok = after[:hlen]
                consider_head(head_tok, 0.18, "l1_exact")
                l1_candidates.append((after, 0.55))

        if recent:
            consider_head(recent, 0.18, "l1_recent")

        def no_reading() -> dict:
            return {
                "show": False,
                "text": "",
                "first_word": "",
                "replace_composing": True,
                "matched_head": "",
                "score": 0.0,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "req_id": req_id,
                "stale": self._is_stale(session_key, req_id),
            }

        if not head_pool:
            return no_reading()
        best_head, best_hlen, best_hscore, best_src = max(head_pool.values(), key=lambda x: x[2])

        # A three-initial abbreviation often spans several model tokens.
        # Rime can offer an unrelated but very fluent word. When the whole
        # reading lacks support, use the same single rollout to finish a
        # contextually likely stem, then check *all* letters before caching.
        unsupported_initials = (
            not line_suffix.strip() and len(raw_pinyin) >= 3
            and best_hlen == len(best_head) == len(raw_pinyin) and best_head != recent
            and best_src in ("rime_preview", "rime_cand")
            and not self._pinyin.is_full_pinyin_match(best_head, raw_pinyin)
            and not any(p >= 0.005 and tok.startswith(best_head) for tok, p in step1)
        )
        if unsupported_initials:
            for tok, prob in step1:
                if prob < 0.005:
                    break
                if (0 < len(tok) < len(raw_pinyin) and self._is_pure_han(tok)
                        and not self._pinyin.match_prefix(tok, raw_pinyin)[0]
                        and self._pinyin.is_partial_pinyin_prefix(tok, raw_pinyin)[0]):
                    best_head, best_hlen, best_hscore, best_src = tok, len(tok), prob, "llm_stem"
                    break

        # Ensure matched_head reflects the Han characters aligned with raw_pinyin
        matched_head = best_head[:best_hlen] if best_hlen <= len(best_head) else best_head
        if best_src in ("rime_preview", "rime_cand"):
            matched_head = best_head

        # Roll out sentence continuation starting after `best_head`
        rollout_prefix = eff_prefix + best_head
        rollout_prompt = prompt + best_head
        rollout_case = {**case, "prefix": rollout_prefix, "suffix": full_suffix}
        extra_cands = list(mem.prefix_memory_candidates(rollout_case, max_cands=3))
        seen_extra = {t for t, _ in extra_cands}
        for after_txt, l1_s in l1_candidates:
            if after_txt.startswith(best_head) and len(after_txt) > len(best_head):
                tail_txt = after_txt[len(best_head) :]
                if tail_txt not in seen_extra:
                    seen_extra.add(tail_txt)
                    extra_cands.append((tail_txt, l1_s))
        needs_memory = unsupported_initials and best_src != "llm_stem"
        if needs_memory and not any(t and c >= 0.40 for t, c in extra_cands):
            # No possible evidence for this reading. Skip a model call whose
            # fluent continuation could never make the unverified head valid.
            return no_reading()
        # A head alone bridges the gap only if the remembered text after it
        # starts directly with the existing suffix (or its recorded prefix).
        mem_bridged = bool(line_suffix.strip()) and any(
            direct_suffix_overlap(tail, line_suffix) for tail, _ in extra_cands if tail
        )
        rerank_fn = lambda cand: mem.ngram_bonus(rollout_case, cand)  # noqa: E731

        with self._gpu_lock:
            if self._is_stale(session_key, req_id):
                return {
                    "show": False,
                    "text": "",
                    "first_word": "",
                    "replace_composing": True,
                    "matched_head": converted_prefix + matched_head,
                    "score": 0.0,
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "req_id": req_id,
                    "stale": True,
                }
            try:
                res = self._decoder.predict(
                    rollout_prompt,
                    rollout_prefix,
                    rerank_bonus_fn=rerank_fn,
                    extra_candidates=extra_cands,
                    cache_prompt=True,
                    **({"initial_chars": len(best_head)} if isinstance(self._decoder, CompletionDecoder) else {}),
                    **({"suffix": full_suffix} if line_suffix.strip() else {}),
                )
            except Exception as exc:
                sys.stderr.write(f"[ai_daemon] composing decode error: {type(exc).__name__}: {exc}\n")
                sys.stderr.flush()
                return {
                    "show": False,
                    "text": "",
                    "first_word": "",
                    "replace_composing": True,
                    "matched_head": converted_prefix + matched_head,
                    "score": 0.0,
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "req_id": req_id,
                    "error": type(exc).__name__,
                }

        cont_text = str(res.get("pred", "") or "")
        raw_scores = res.get("scores") or {}
        cont_score = float(raw_scores.get("combined", 0.0))
        fim_close_prob = float(raw_scores.get("fim_close_prob", 0.0))
        # Overlap after an insertion cannot justify a bare head if the
        # composing gate subsequently drops that insertion.
        dec_bridged = not cont_text and bool(raw_scores.get("bridged_suffix", False))
        if line_suffix.strip() and cont_text:
            cont_text = trim_suffix_overlap(cont_text, line_suffix)

        # The decoder discounts a lone character for a standalone suggestion.
        # A strong next token can complete a word already being composed,
        # e.g. 打 + 开 or 整理 + 好. Do not revive the discarded tail.
        p_first = float(raw_scores.get("p_first", 0.0))
        if (len(cont_text) == 1 and best_head + cont_text in self._seg_vocab
                and p_first >= self._decoder_cfg["dominance_prob"]):
            cont_score = max(cont_score, p_first)

        # Dynamic composing continuation gate:
        # Prevent weak unbacked `cont_text` from piggybacking on a strong `best_head`.
        p_head_norm = min(1.0, max(0.0, best_hscore))
        head_extends = len(best_head) > len(matched_head)
        head_resolves_abbrev = len(best_head) >= 2 and best_head != eff_preview
        head_bridges_mid = bool(line_suffix.strip()) and len(best_head) >= 1 and (
            dec_bridged or mem_bridged or fim_close_prob >= 0.15 or p_head_norm >= 0.15
        )
        head_useful_alone = head_extends or head_resolves_abbrev or head_bridges_mid
        # A shared opening does not back conflicting text after the split.
        l1_backs_cont = bool(cont_text) and any(
            c >= 0.40 and (t == cont_text or (len(cont_text) >= 2 and t.startswith(cont_text)))
            for t, c in extra_cands
        )
        weak_cont_suppressed = False
        cont_was_dropped = False
        if cont_text and not l1_backs_cont:
            if head_useful_alone and cont_score < max(threshold, 0.24):
                cont_text = ""
                cont_was_dropped = True
            elif not head_useful_alone and cont_score < max(threshold * 0.85, 0.16):
                cont_text = ""
                cont_was_dropped = True
                weak_cont_suppressed = True

        full_text = best_head + cont_text
        if line_suffix.strip():
            full_text = trim_suffix_overlap(full_text, line_suffix)

        # Combine head plausibility with continuation confidence (never reuse score from a dropped tail!)
        kept_cont_score = 0.0 if cont_was_dropped else cont_score
        eff_cont_score = max(kept_cont_score, fim_close_prob) if (line_suffix.strip() and not cont_text) else kept_cont_score
        if best_src == "l1_exact":
            score = min(1.0, max(eff_cont_score, 0.50 * eff_cont_score + 0.50 * min(1.0, p_head_norm + 0.35)))
        elif best_src == "llm_step1" and (
            best_hlen >= 2 or (line_suffix.strip() and len(best_head) > len(matched_head))
        ):
            score = min(1.0, max(eff_cont_score, 0.65 * eff_cont_score + 0.35 * min(1.0, p_head_norm + 0.20)))
        else:
            score = min(1.0, 0.72 * eff_cont_score + 0.28 * p_head_norm)
        if line_suffix.strip() and not cont_text and len(full_text) >= 1:
            # R11: Only apply single-word mid-sentence closure boost when backed by:
            #   (a) exact causal L1 memory bridge (`mem_bridged`), OR
            #   (b) genuine bidirectional FIM token-ID input (`used_bidirectional_fim`) AND
            #       full-word probability (strictly excluding partial 1-char prefix tokens like "日" for "日志")
            #       or explicit beam bridge / stop-overlap close mass.
            full_word_fim_prob = (
                sum(p for tok, p in step1 if tok == best_head or tok.startswith(best_head))
                if used_bidirectional_fim
                else 0.0
            )
            if mem_bridged:
                score = max(score, 0.68)
            elif used_bidirectional_fim:
                if full_word_fim_prob >= 0.20:
                    score = max(score, min(1.0, 0.50 + 0.60 * full_word_fim_prob))
                elif full_word_fim_prob >= 0.10:
                    score = max(score, min(0.44, 0.22 + 0.40 * full_word_fim_prob))
                if dec_bridged or fim_close_prob >= 0.25:
                    score = max(score, 0.62)

        if best_src == "llm_stem":
            valid, n = self._pinyin.match_prefix(full_text, raw_pinyin)
            if not valid or n <= len(best_head):
                return no_reading()
            matched_head = full_text[:n]
        elif needs_memory and not l1_backs_cont:
            return no_reading()

        first_word = self._compute_composing_first_word(
            full_text, matched_head, finish_word=best_src in ("llm_stem", "l1_recent")
        )
        # Only show composing ghost when we actually predict beyond repeating Rime's single word,
        # OR when resolving an abbreviated/corrected phrase (>= 2 chars and differing from Rime's preview),
        # OR when mid-sentence FIM confirms `full_text` cleanly bridges the gap into `line_suffix`.
        adds_beyond_head = len(full_text) > len(matched_head)
        resolves_abbrev = (
            len(full_text) >= 2
            and full_text != eff_preview
        )
        bridged_mid_sentence = bool(line_suffix.strip()) and len(full_text) >= 1 and (
            dec_bridged or mem_bridged or fim_close_prob >= 0.15 or p_head_norm >= 0.15
        )
        useful = (not weak_cont_suppressed) and (adds_beyond_head or resolves_abbrev or bridged_mid_sentence)
        show = bool(full_text) and useful and score >= threshold

        # A hidden or low-confidence guess must not suppress a fresh prediction
        # after commit or overwrite one already computed for the same prefix.
        warm_score = kept_cont_score if cont_text else max(kept_cont_score, p_head_norm)
        warm_entries = {}
        if show and warm_score >= threshold:
            for accepted in dict.fromkeys((matched_head, eff_preview, first_word)):
                if not accepted or not full_text.startswith(accepted) or len(accepted) >= len(full_text):
                    continue
                warm_key = self._cache_key(
                    source, session, history, in_msg, eff_prefix + accepted, suffix=full_suffix, mem_version=mem_ver
                )
                warm_entries[warm_key] = {"text": full_text[len(accepted):], "score": warm_score}

        if not self._cache_if_current(session_key, req_id, warm_entries):
            return {
                "show": False,
                "text": "",
                "first_word": "",
                "replace_composing": True,
                "matched_head": converted_prefix + matched_head,
                "score": round(score, 4),
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "req_id": req_id,
                "stale": True,
            }

        return {
            "show": show,
            "text": (converted_prefix + full_text) if show else "",
            "first_word": (converted_prefix + first_word) if show else "",
            "replace_composing": True,
            "matched_head": (converted_prefix + matched_head) if show else "",
            "score": round(score, 4),
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "req_id": req_id,
        }

    def predict(self, payload: dict) -> dict:
        t0 = time.perf_counter()
        req_id = int(payload.get("req_id", 0) or 0)
        prefix = str(payload.get("prefix", "") or "")
        in_msg = str(payload.get("in_msg", "") or "")
        raw_suffix = str(payload.get("suffix", "") or "")
        app_raw = str(payload.get("app", "") or "")
        session = str(payload.get("session", "") or "default").strip() or "default"
        thr_val = payload.get("threshold")
        threshold = self.default_threshold if thr_val is None else float(thr_val)
        raw_composing = payload.get("composing")
        composing = raw_composing if isinstance(raw_composing, dict) else None
        has_composing = bool(composing and len(normalize_pinyin(str(composing.get("pinyin", "") or ""))) >= 2)
        app_label, source = resolve_app_info(app_raw)
        session_key = f"{source}:{session}"
        self._register_req_id(session_key, req_id)

        if not prefix.strip() and not has_composing:
            return {
                "show": False,
                "text": "",
                "first_word": "",
                "score": 0.0,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "req_id": req_id,
            }

        # Suppress non-composing prediction on bare Markdown/numbered list markers (e.g. "4. ", "1. ", "- ").
        if not has_composing and not has_meaningful_prefix(prefix):
            return {
                "show": False,
                "text": "",
                "first_word": "",
                "score": 0.0,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "req_id": req_id,
            }

        # Suppress completion when trailing prefix OR composing raw input looks like a secret/key/hash/email fragment,
        # and sanitize across `in_msg\nprefix[+composing]suffix` boundaries BEFORE identifier/L1/LLM access (V2).
        comp_raw = str(composing.get("pinyin", "") or "") if composing else ""
        comp_prev = str(composing.get("preview", "") or "") if composing else ""
        secret_pfx_re = re.compile(
            r"(?:sk-[A-Za-z0-9_\-]*|ghp_[A-Za-z0-9]*|github_pat_[A-Za-z0-9_]*|AKIA[A-Z0-9]*|"
            r"[0-9a-fA-F]{10,}|[A-Za-z0-9._%+\-]+@)$"
        )
        if (
            secret_pfx_re.search(prefix)
            or (comp_raw and secret_pfx_re.search(comp_raw))
            or (re.search(r"[0-9a-fA-F]{5,}$", prefix) and re.search(r"\b[0-9a-fA-F]{10,}\b", in_msg))
        ):
            return {
                "show": False,
                "text": "",
                "first_word": "",
                "score": 0.0,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "req_id": req_id,
            }
        blocked, in_msg, prefix, full_suffix = _sanitize_request_context(
            in_msg, prefix, raw_suffix, comp_probe=comp_prev, raw_pinyin=comp_raw
        )
        if blocked:
            return {
                "show": False,
                "text": "",
                "first_word": "",
                "score": 0.0,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "req_id": req_id,
            }
        line_suffix = full_suffix.split("\r", 1)[0].split("\n", 1)[0]

        with self._mem_lock:
            mem = self._memory
            mem_ver = self._mem_version
            fallback_hist = list(self._session_history.get(session_key, ()))
            now_iso = self._next_monotonic_iso()

        fallback_hist = self._screen_history(fallback_hist)
        history = self._normalize_history(payload.get("history"), fallback_hist)

        # Handle lock-free identifier hits BEFORE checking sleeping LLM!
        if has_composing and composing is not None:
            raw_input = str(composing.get("pinyin", "") or "").strip()
            converted_prefix = str(composing.get("converted_prefix", "") or "")
            preview = str(composing.get("preview", "") or "").strip()
            id_match = self._ident_index.match_composing(
                raw_input=raw_input,
                preview=preview,
                converted_prefix=converted_prefix,
                in_msg=in_msg[-600:],
                prefix=prefix,
                history=history[-4:],
                source=source,
                seg_vocab=self._seg_vocab,
                session_history=fallback_hist,
                suffix=full_suffix,
            )
            if id_match is not None and id_match.score >= threshold:
                self._ensure_awake_async()
                return {
                    "show": True,
                    "text": id_match.text,
                    "first_word": id_match.first_word,
                    "replace_composing": True,
                    "matched_head": id_match.matched_head,
                    "score": round(id_match.score, 4),
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "req_id": req_id,
                    "source": "identifier",
                }
        else:
            ascii_id_match = self._ident_index.match_direct_ascii(
                in_msg=in_msg[-600:],
                prefix=prefix,
                history=history[-4:],
                source=source,
                session_history=fallback_hist,
                suffix=full_suffix,
            )
            if ascii_id_match is not None and ascii_id_match.score >= threshold:
                self._ensure_awake_async()
                return {
                    "show": True,
                    "text": ascii_id_match.text,
                    "first_word": ascii_id_match.first_word,
                    "score": round(ascii_id_match.score, 4),
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "req_id": req_id,
                    "source": "identifier",
                }

        self._ensure_awake_async()
        if not self.is_ready() or self._decoder is None:
            return {
                "show": False,
                "text": "",
                "first_word": "",
                "score": 0.0,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "req_id": req_id,
                "not_ready": True,
                "warming_up": bool(self._booting or self._waking),
            }

        if has_composing and composing is not None:
            return self._predict_composing(
                t0=t0,
                req_id=req_id,
                session_key=session_key,
                source=source,
                app_label=app_label,
                session=session,
                history=history,
                session_history=fallback_hist,
                in_msg=in_msg,
                prefix=prefix,
                composing=composing,
                threshold=threshold,
                mem=mem,
                now_iso=now_iso,
                full_suffix=full_suffix,
                line_suffix=line_suffix,
                mem_version=mem_ver,
            )

        # Never cache/log raw sensitive inputs; check cache key via SHA-256 hash only.
        # Lock-free (<1ms) direct-ASCII code identifier suffix completion runs BEFORE GPU lock.
        with self._mem_lock:
            sess_hist_snap = list(self._session_history.get(session_key, ()))
        ascii_id_match = self._ident_index.match_direct_ascii(
            in_msg=in_msg[-600:],
            prefix=prefix,
            history=history[-4:],
            source=source,
            session_history=self._screen_history(sess_hist_snap),
            suffix=full_suffix,
        )
        if ascii_id_match is not None and ascii_id_match.score >= threshold:
            return {
                "show": True,
                "text": ascii_id_match.text,
                "first_word": ascii_id_match.first_word,
                "score": round(ascii_id_match.score, 4),
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "req_id": req_id,
                "source": "identifier",
            }

        cache_key = self._cache_key(source, session, history, in_msg, prefix, suffix=full_suffix, mem_version=mem_ver)
        cached = self._cache.get(cache_key)
        # A cache hit can also belong to a superseded keystroke.
        if self._is_stale(session_key, req_id):
            return {
                "show": False,
                "text": "",
                "first_word": "",
                "score": 0.0,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "req_id": req_id,
                "stale": True,
            }
        if cached is not None:
            text = cached["text"]
            score = cached["score"]
            show = bool(text) and score >= threshold
            return {
                "show": show,
                "text": text if show else "",
                "first_word": self._compute_first_word(text) if show else "",
                "score": round(score, 4),
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "req_id": req_id,
            }

        case = {
            "id": f"live-pred-{req_id}",
            "msg_id": f"__live_pred_{req_id}__",
            "source": source,
            "app": app_label,
            "session": session,
            "ts": now_iso,
            "history": history[-4:],
            "in_msg": in_msg[-600:],
            "prefix": prefix,
            "suffix": full_suffix,
        }

        examples = mem.retrieve(case, top_k=4, max_chars=280)
        prompt = mem.build_l1_prompt(case, examples)
        extra_candidates = mem.prefix_memory_candidates(case, max_cands=3)
        rerank_bonus_fn = lambda cand: mem.ngram_bonus(case, cand)  # noqa: E731

        # Serialize GPU inference; drop immediately if a newer req_id arrived for this session while queued.
        with self._gpu_lock:
            if self._is_stale(session_key, req_id):
                return {
                    "show": False,
                    "text": "",
                    "first_word": "",
                    "score": 0.0,
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "req_id": req_id,
                    "stale": True,
                }
            try:
                res = self._decoder.predict(
                    prompt,
                    prefix,
                    rerank_bonus_fn=rerank_bonus_fn,
                    extra_candidates=extra_candidates,
                    cache_prompt=True,
                    **({"suffix": full_suffix} if line_suffix.strip() else {}),
                )
            except Exception as exc:
                sys.stderr.write(f"[ai_daemon] decode error: {type(exc).__name__}: {exc}\n")
                sys.stderr.flush()
                return {
                    "show": False,
                    "text": "",
                    "first_word": "",
                    "score": 0.0,
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "req_id": req_id,
                    "error": type(exc).__name__,
                }

        text = str(res.get("pred", "") or "")
        if line_suffix.strip() and text:
            text = trim_suffix_overlap(text, line_suffix)
        score = float((res.get("scores") or {}).get("combined", 0.0)) if text else 0.0
        # If a newer keystroke arrived for this session during decode, suppress outdated suggestion.
        if not self._cache_if_current(session_key, req_id, {cache_key: {"text": text, "score": score}}):
            return {
                "show": False,
                "text": "",
                "first_word": "",
                "score": round(score, 4),
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "req_id": req_id,
                "stale": True,
            }

        show = bool(text) and score >= threshold
        first_word = self._compute_first_word(text) if show else ""
        return {
            "show": show,
            "text": text if show else "",
            "first_word": first_word,
            "score": round(score, 4),
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "req_id": req_id,
        }

    def _rerank_identity(
        self,
        raw_cands: list[str],
        req_id: int,
        t0: float,
        top_score: float = 0.0,
        stale: bool = False,
        not_ready: bool = False,
        warming_up: bool = False,
    ) -> dict:
        order = list(range(len(raw_cands)))
        out = {
            "changed": False,
            "order": order,
            "candidates": list(raw_cands),
            "top_score": round(float(top_score), 4),
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "req_id": req_id,
        }
        if stale:
            out["stale"] = True
        if not_ready:
            out["not_ready"] = True
        if warming_up:
            out["warming_up"] = True
        return out

    def rerank(self, payload: dict, *, prefetch_only: bool = False, left_only: bool = False) -> dict:
        """Context-aware local LLM + L2 homophone candidate reranking (`POST /rerank`)."""
        t0 = time.perf_counter()
        req_id = int(payload.get("req_id", 0) or 0)
        raw_cands_in = payload.get("candidates")
        req_candidates = [str(c) for c in raw_cands_in] if isinstance(raw_cands_in, list) else []

        app_raw = str(payload.get("app", "") or "")
        session = str(payload.get("session", "") or "default").strip() or "default"
        app_label, source = resolve_app_info(app_raw)
        session_key = f"{source}:{session}"
        self._register_rerank_req_id(session_key, req_id)

        if not prefetch_only and len(req_candidates) < 2:
            return self._rerank_identity(req_candidates, req_id, t0)
        if not self._ensure_awake_async() or self._decoder is None:
            return self._rerank_identity(
                req_candidates,
                req_id,
                t0,
                not_ready=True,
                warming_up=bool(self._booting or self._waking),
            )

        # Strip list markers, sanitize secrets/PII across newline & cursor boundaries (V2), and enforce guardrail.
        raw_prefix = str(payload.get("prefix", "") or "")
        raw_in_msg = str(payload.get("in_msg", "") or "")
        raw_suffix = str(payload.get("suffix", "") or "")
        blocked, raw_in_msg, raw_prefix, full_suffix = _sanitize_request_context(
            raw_in_msg, raw_prefix, raw_suffix, raw_pinyin=str(payload.get("pinyin") or "")
        )
        if blocked:
            return self._rerank_identity(req_candidates, req_id, t0)
        line_suffix = full_suffix.split("\r", 1)[0].split("\n", 1)[0]
        prefix = strip_list_marker(raw_prefix)
        in_msg = "\n".join(strip_list_marker(line) for line in raw_in_msg.splitlines())
        line_suf_clean = strip_list_marker(line_suffix)

        if self._parallel_rerank and line_suf_clean.strip():
            # For an insertion inside a paragraph, match the same line on
            # both sides of the caret. Validate the whole field above first.
            # Leave completion and empty-line ranking their full context.
            boundary = max(raw_prefix.rfind("\r"), raw_prefix.rfind("\n"))
            if boundary >= 0:
                active = strip_list_marker(raw_prefix[boundary + 1:])
                if active.strip():
                    prefix = active

        with self._mem_lock:
            mem = self._memory
            mem_ver = self._mem_version
            fallback_hist = list(self._session_history.get(session_key, ()))
            now_iso = self._next_monotonic_iso()

        raw_hist_arg = payload.get("history")
        history = [
            "\n".join(strip_list_marker(line) for line in h.splitlines()).strip()[:200]
            for h in self._screen_history(raw_hist_arg if isinstance(raw_hist_arg, list) else fallback_hist)
        ]
        history = [h for h in history if h]

        if not prefix.strip() and not in_msg.strip() and not history and not line_suf_clean.strip():
            return self._rerank_identity(req_candidates, req_id, t0)

        c0 = req_candidates[0].strip() if req_candidates else ""
        if not prefetch_only and (not c0 or not self._is_pure_han(c0)):
            return self._rerank_identity(req_candidates, req_id, t0)

        target_len = len(c0)
        eligible = [
            i for i, c in enumerate(req_candidates[:9])
            if self._is_pure_han(c.strip()) and len(c.strip()) == target_len
        ][:6]
        if not prefetch_only and len(eligible) < 2:
            return self._rerank_identity(req_candidates, req_id, t0)

        if self._is_rerank_stale(session_key, req_id):
            return self._rerank_identity(req_candidates, req_id, t0, stale=True)

        case = {
            "id": f"live-rerank-{req_id}",
            "msg_id": f"__live_rerank_{req_id}__",
            "source": source,
            "app": app_label,
            "session": session,
            "ts": now_iso,
            "history": history[-4:],
            "in_msg": in_msg[-600:],
            "prefix": prefix,
            "suffix": full_suffix,
        }
        # Windows may ask for a provisional order while the more expensive
        # FIM probe runs. Always sanitize both sides of the caret first.
        has_inline_suf = not left_only and bool(line_suf_clean.strip())
        examples = mem.retrieve(case, top_k=4, max_chars=280)
        # For /rerank, use clean ctx prompt (history + in_msg + prefix) without noisy L1 unrelated
        # historical snippets polluting the top-256 next-token distribution! Personal L1/L2 memory
        # still contributes explicitly via `s_mem` (ngram_bonus + right_ngram_bonus + examples + history).
        prompt = mem.build_l1_prompt(case, [])

        # Shared _step1_cache key: context BEFORE active pinyin stays identical across keystrokes.
        # Use distinct namespaces (`rr|` for L2R, `rrfim|` for FIM with `line_suffix`).
        step1_key = f"rr|{self._cache_key(source, session, history, in_msg, prefix, mem_version=mem_ver)}"
        step1 = self._get_step1_probs(
            prompt=prompt,
            cache_key=step1_key,
            session_key=session_key,
            req_id=req_id,
            is_rerank=True,
            n_probs=256,
        )
        if step1 is None:
            return self._rerank_identity(req_candidates, req_id, t0, stale=True)

        step1_map: dict[str, float] = {}
        for tok, p in step1:
            if tok not in step1_map or p > step1_map[tok]:
                step1_map[tok] = p

        # Optional bidirectional FIM step-1 probe when editing mid-line (`line_suffix` non-empty).
        fim_exact_probs: dict[int, float] = {}
        fim_merged_probs: dict[int, float] = {}
        if has_inline_suf:
            fim_key = self._cache_key(source, session, history, in_msg, prefix,
                                      suffix=line_suffix, mem_version=mem_ver)
            fim_step1 = self._rank_fim_probs(prompt, line_suffix, fim_key, session_key, req_id)
            if fim_step1 is None:
                return self._rerank_identity(req_candidates, req_id, t0, stale=True)
            suf_lstrip = line_suffix.lstrip()
            for idx in eligible:
                c = req_candidates[idx].strip()
                exact_m = 0.0
                merged_m = 0.0
                for tok, p in fim_step1:
                    if tok == c:
                        exact_m += p
                    elif len(c) == 1 and tok.startswith(c) and len(tok) >= 2 and suf_lstrip.startswith(tok[1:]):
                        # Merged right-boundary token e.g. "的态度" for candidate "的" before "态度"
                        merged_m += p
                fim_exact_probs[idx] = exact_m
                fim_merged_probs[idx] = merged_m

        if prefetch_only:
            # Ranking also checks tokens which span the last one or two Han
            # characters and the next syllable. Prepare those distributions
            # while the user is still typing the next word.
            for m in (1, 2):
                tail = prefix[-m:]
                if len(tail) == m and self._is_pure_han(tail) and prompt.endswith(tail):
                    self._get_step1_probs(prompt=prompt[:-m], cache_key=f"{step1_key}|heal:{m}",
                                          session_key=session_key, req_id=req_id, is_rerank=True)
            return self._rerank_identity(req_candidates, req_id, t0)

        # 1. Direct single-token probabilities
        p_llm: dict[int, float] = {}
        for idx in eligible:
            c = req_candidates[idx].strip()
            p_l2r = step1_map.get(c, 0.0)
            if has_inline_suf:
                if self._parallel_rerank and len(c) == 1:
                    # The ordinary next-token distribution can also contain
                    # a whole word that bridges the caret (时 + 间 => 时间).
                    # Reuse the same weight as for merged FIM tokens.
                    p_l2r += 1.5 * sum(p for tok, p in step1 if len(tok) > 1 and tok.startswith(c)
                                       and line_suffix.startswith(tok[1:]))
                # Qwen3-1.7B-Base `<|fim_middle|>` has a strong bare-token stopword prior (e.g. "的"),
                # whereas merged right-boundary tokens (e.g. "的态度") are a crisp high-precision signal.
                # Combine L2R with damped exact FIM + strong merged right-boundary evidence.
                p_llm[idx] = min(
                    1.0,
                    max(p_l2r, 0.20 * fim_exact_probs.get(idx, 0.0)) + 1.5 * fim_merged_probs.get(idx, 0.0),
                )
            else:
                p_llm[idx] = p_l2r

        # 1b. If mid-line editing and ALL candidates missed top-256 (e.g. empty-prefix "|堆栈报错"),
        #     run a single fast candidate-only grammar choice probe on slot 1 (no full-vocab sweep).
        if has_inline_suf and max(p_llm.values(), default=0.0) < 0.005:
            choice_key = f"rrc|{self._cache_key(source, session, history, in_msg, prefix, suffix=line_suffix, mem_version=mem_ver)}|{'/'.join(req_candidates[i].strip() for i in eligible)}"
            cached_c = self._step1_cache.get(choice_key)
            choice_probs: dict[str, float] | None = cached_c.get("choice") if cached_c else None
            if choice_probs is None:
                alts = " | ".join(f'"{req_candidates[i].strip()}"' for i in eligible)
                # Use clean L2R prompt for fallback choice (avoids FIM rare-char noise when
                # candidates are outside top-256, e.g. empty-prefix or multi-char tech words).
                c_prompt: str | list[int] = prompt
                try:
                    with self._rank_lock:
                        if self._is_rerank_stale(session_key, req_id):
                            return self._rerank_identity(req_candidates, req_id, t0, stale=True)
                        payload_c: dict = {
                            "prompt": c_prompt,
                            "n_predict": 1,
                            "temperature": 1.0,
                            "top_k": 0,
                            "top_p": 1.0,
                            "min_p": 0.0,
                            "grammar": f"root ::= {alts}",
                            "n_probs": len(eligible) + 6,
                            "post_sampling_probs": True,
                            "cache_prompt": True,
                            "seed": self._decoder.seed,
                        }
                        if hasattr(self._decoder, "_transport_mode") and self._decoder._transport_mode() == "http":  # noqa: SLF001
                            srv_cfg = getattr(self._decoder.server, "cfg", None) or {}
                            if int(srv_cfg.get("n_parallel", 1)) >= 2:
                                payload_c["id_slot"] = 1
                        if self._parallel_rerank and isinstance(self._decoder, CompletionDecoder):
                            words = [req_candidates[i].strip() for i in eligible]
                            resp_c = self._decoder.probe_choices(payload_c, words)
                        else:
                            resp_c = self._decoder._raw_completion(payload_c)  # noqa: SLF001
                    cps_c = resp_c.get("completion_probabilities") or []
                    entries_c = (cps_c[0].get("top_probs") or cps_c[0].get("top_logprobs") or []) if cps_c else []
                    choice_probs = {}
                    for e in entries_c:
                        tok_s = self._decoder._tok_entry_str(e)  # noqa: SLF001
                        if not tok_s:
                            continue
                        pv = float(e.get("prob", 0.0)) if "prob" in e else math.exp(float(e.get("logprob", -30.0)))
                        choice_probs[tok_s] = choice_probs.get(tok_s, 0.0) + pv
                    if choice_probs:
                        self._step1_cache.put(choice_key, {"choice": choice_probs})
                except Exception:
                    choice_probs = {}
            if choice_probs:
                for idx in eligible:
                    c = req_candidates[idx].strip()
                    pc = choice_probs.get(c, 0.0)
                    if pc <= 0.0 and len(c) >= 2:
                        # Fallback to first Han char token only if exact multi-char token not split identically
                        pc = choice_probs.get(c[0], 0.0) * 0.65
                    if pc > p_llm[idx]:
                        p_llm[idx] = pc * 0.25  # keep calibrated relative to normal top-256 scale

        # 2. Multi-token words (len >= 2): probe at most top-2 distinct prefix tokens with p0 >= 0.008
        if target_len >= 2:
            prefix_best: dict[str, float] = {}
            cand_prefix_map: dict[int, tuple[str, float]] = {}
            for idx in eligible:
                c = req_candidates[idx].strip()
                best_t0 = ""
                best_p0 = 0.0
                for k in range(len(c) - 1, 0, -1):
                    t0_tok = c[:k]
                    p0 = step1_map.get(t0_tok, 0.0)
                    if p0 >= 0.008 and p0 > best_p0:
                        best_t0, best_p0 = t0_tok, p0
                if best_t0:
                    cand_prefix_map[idx] = (best_t0, best_p0)
                    if best_p0 > prefix_best.get(best_t0, 0.0):
                        prefix_best[best_t0] = best_p0

            top_t0s = [
                t0_tok
                for t0_tok, _ in sorted(prefix_best.items(), key=lambda kv: kv[1], reverse=True)[:2]
            ]
            step2_maps: dict[str, dict[str, float]] = {}
            for t0_tok in top_t0s:
                s2 = self._get_step1_probs(
                    prompt=prompt + t0_tok,
                    cache_key=f"{step1_key}|s2:{t0_tok}",
                    session_key=session_key,
                    req_id=req_id,
                    is_rerank=True,
                    n_probs=256,
                )
                if s2 is None:
                    return self._rerank_identity(req_candidates, req_id, t0, stale=True)
                s2_map: dict[str, float] = {}
                for tok, p in s2:
                    if tok not in s2_map or p > s2_map[tok]:
                        s2_map[tok] = p
                step2_maps[t0_tok] = s2_map

            for idx, (t0_tok, p0) in cand_prefix_map.items():
                s2_map = step2_maps.get(t0_tok)
                if not s2_map:
                    continue
                rem = req_candidates[idx].strip()[len(t0_tok):]
                p_multi = p0 * s2_map.get(rem, 0.0)
                if p_multi > p_llm[idx]:
                    p_llm[idx] = p_multi

        # 3. Cross-boundary 1-2 char Token Healing (unmasked plain step-1 probe, no GBNF)
        vocab = getattr(self._decoder, "vocab", None)
        bytes_to_ids = getattr(vocab, "bytes_to_ids", None) or {}
        if bytes_to_ids:
            for m in (1, 2):
                if len(prefix) < m:
                    continue
                tail = prefix[-m:]
                if not self._is_pure_han(tail) or not prompt.endswith(tail):
                    continue
                has_merged = any(
                    (tail + req_candidates[idx].strip()).encode("utf-8") in bytes_to_ids
                    and not (
                        m == 1
                        and len(prefix) >= 2
                        and req_candidates[idx].strip() in ("的", "地", "得", "了", "着", "过", "吗", "呢", "吧", "啊")
                        and prefix[-2:] in self._seg_vocab
                    )
                    for idx in eligible
                )
                if not has_merged:
                    continue
                base_step1 = self._get_step1_probs(
                    prompt=prompt[:-m],
                    cache_key=f"{step1_key}|heal:{m}",
                    session_key=session_key,
                    req_id=req_id,
                    is_rerank=True,
                    n_probs=256,
                )
                if base_step1 is None:
                    return self._rerank_identity(req_candidates, req_id, t0, stale=True)
                base_map: dict[str, float] = {}
                tail_mass = 0.0
                for tok, p in base_step1:
                    if tok not in base_map or p > base_map[tok]:
                        base_map[tok] = p
                    if tok.startswith(tail):
                        tail_mass += p
                denom = max(tail_mass, 1e-4)
                for idx in eligible:
                    c = req_candidates[idx].strip()
                    if (
                        m == 1
                        and len(prefix) >= 2
                        and c in ("的", "地", "得", "了", "着", "过", "吗", "呢", "吧", "啊")
                        and prefix[-2:] in self._seg_vocab
                    ):
                        continue
                    p_merged = base_map.get(tail + c, 0.0)
                    if p_merged > 0.0:
                        p_heal = min(1.0, p_merged / denom)
                        if p_heal > p_llm[idx]:
                            p_llm[idx] = p_heal

        # Personal L1/L2 Memory Score (also check active session `history` directly!)
        s_mem: dict[int, float] = {}
        p_join = prefix[-min(len(prefix), 2):] if prefix else ""
        mem_sources = list(examples) + [h for h in history if h]
        for idx in eligible:
            c = req_candidates[idx].strip()
            nb = mem.ngram_bonus(case, c)
            rnb = mem.right_ngram_bonus(case, c, line_suffix) if has_inline_suf else 0.0
            ex_hit = 0.25 if (p_join and any((p_join + c) in ex for ex in examples)) else 0.0
            hist_hit = 0.0
            if any(c in h for h in history):
                # Candidate term appeared verbatim in the current session's recent history
                hist_hit = 0.55 if len(c) >= 2 else 0.25
            elif len(c) >= 2 and any(c in ex for ex in mem_sources):
                hist_hit = 0.22
            s_mem[idx] = nb + 0.65 * rnb + ex_hit + hist_hit

        # 5. Conservative Promotion Gate (protect muscle memory!)
        def combined_score(idx: int) -> float:
            # Gentle Rime rank prior favoring smaller original index
            rank_prior = 0.015 / (1.0 + idx)
            return p_llm[idx] + 0.35 * s_mem[idx] + rank_prior

        idx0 = eligible[0]
        scores = {idx: combined_score(idx) for idx in eligible}

        # Top-1 promotion gate
        # Promote when:
        #   (a) LLM clearly prefers idx over c0 (p >= 0.015 and >= 2.2x c0), OR
        #   (b) LLM gives strong relative preference inside the homophone group (p >= 0.004 and >= 5.0x c0,
        #       with c0 essentially absent from top-256 e.g. p0 < 0.001), OR
        #   (c) Personal L1/L2 memory strongly favors idx.
        best_idx = idx0
        best_s = scores[idx0]
        for idx in eligible[1:]:
            pl = p_llm[idx]
            p0_c = p_llm[idx0]
            sm = s_mem[idx]
            llm_wins = (pl >= 0.015 and pl >= 2.2 * max(p0_c, 0.002)) or (
                pl >= 0.004 and p0_c < 0.001 and pl >= 5.0 * max(p0_c, 0.0002)
            )
            mem_wins = sm >= 0.50 and sm >= s_mem[idx0] + 0.22
            if (llm_wins or mem_wins) and scores[idx] > best_s:
                best_idx = idx
                best_s = scores[idx]

        # Build reordered eligible list preserving Rime relative order unless secondary gate fires
        if best_idx != idx0:
            reordered_elig = [best_idx] + [i for i in eligible if i != best_idx]
        else:
            reordered_elig = list(eligible)

        # Secondary slot reordering (positions 1..len-1 among eligible)
        # Bubble a later candidate up only if >=2.5x higher combined score AND p_llm >= 0.02
        changed_sec = True
        while changed_sec:
            changed_sec = False
            for pos in range(1, len(reordered_elig) - 1):
                cur_i = reordered_elig[pos]
                nxt_i = reordered_elig[pos + 1]
                # Only reorder if nxt is strongly better than cur
                if (
                    p_llm[nxt_i] >= 0.02
                    and scores[nxt_i] >= 2.5 * max(scores[cur_i], 1e-4)
                    and nxt_i > cur_i
                ):
                    reordered_elig[pos], reordered_elig[pos + 1] = nxt_i, cur_i
                    changed_sec = True

        # Place reordered eligible indices back into their original slot positions;
        # keep all non-eligible indices fixed in place.
        order = list(range(len(req_candidates)))
        for slot_pos, new_idx in zip(eligible, reordered_elig):
            order[slot_pos] = new_idx

        changed = order != list(range(len(req_candidates)))
        reordered_cands = [req_candidates[i] for i in order]
        top_score = scores[order[0]] if order[0] in scores else 0.0
        return {
            "changed": changed,
            "order": order,
            "candidates": reordered_cands,
            "top_score": round(float(top_score), 4),
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "req_id": req_id,
        }


def make_handler(state: DaemonState):
    class DaemonHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            # Do not log request bodies or verbose per-keystroke noise.
            return

        def _send_json(self, code: int, obj: dict) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            req_conn = str(self.headers.get("Connection", "") or "").lower()
            keep_alive = req_conn != "close"
            self.close_connection = not keep_alive
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "keep-alive" if keep_alive else "close")
                self.end_headers()
                self.wfile.write(raw)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
                return

        def _read_json(self, max_bytes: int) -> tuple[dict | None, int]:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return None, 400
            if length < 0:
                return None, 400
            if length > max_bytes:
                return None, 413
            body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                obj = json.loads(body.decode("utf-8"))
                return (obj, 200) if isinstance(obj, dict) else (None, 400)
            except Exception:
                return None, 400

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/health":
                self._send_json(200, state.health_payload())
                return
            self._send_json(404, {"error": "not_found"})

        def _send_read_error(self, err_code: int, max_bytes: int) -> None:
            if err_code == 413:
                self._send_json(413, {"error": "payload_too_large", "max_bytes": max_bytes})
            else:
                self._send_json(400, {"error": "invalid_json"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/predict":
                payload, err_code = self._read_json(MAX_PREDICT_BODY_BYTES)
                if payload is None:
                    self._send_read_error(err_code, MAX_PREDICT_BODY_BYTES)
                    return
                self._send_json(200, state.predict(payload))
                return
            if path == "/rerank":
                payload, err_code = self._read_json(MAX_PREDICT_BODY_BYTES)
                if payload is None:
                    self._send_read_error(err_code, MAX_PREDICT_BODY_BYTES)
                    return
                self._send_json(200, state.rerank(payload))
                return
            if path == "/record":
                payload, err_code = self._read_json(MAX_RECORD_BODY_BYTES)
                if payload is None:
                    self._send_read_error(err_code, MAX_RECORD_BODY_BYTES)
                    return
                self._send_json(200, state.record(payload))
                return
            self._send_json(404, {"error": "not_found"})

    return DaemonHandler


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default=DEFAULT_BIND_HOST, help="Bind host (default 127.0.0.1)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help="Daemon HTTP port (default 18181)")
    ap.add_argument("--llama-port", type=int, default=DEFAULT_LLAMA_PORT, help="llama-server port; 0 selects a private loopback port")
    ap.add_argument("--n-gpu-layers", type=int, default=99, choices=(0, 99),
                    help="0 for CPU only, 99 for GPU offload")
    ap.add_argument("--model", default=str(DEFAULT_MODEL), help="Path to GGUF model, or 'auto'")
    ap.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS, help="Seed corpus JSONL path")
    ap.add_argument("--history", type=Path, default=DEFAULT_HISTORY, help="Live history JSONL path")
    ap.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD, help="Default confidence threshold")
    ap.add_argument("--beam-width", type=int, default=DEFAULT_DECODER_CFG["beam_width"],
                    help="Beam width (default %(default)s)")
    ap.add_argument("--n-predict", type=int, default=DEFAULT_DECODER_CFG["n_predict"],
                    help="Max predicted tokens (default %(default)s)")
    ap.add_argument("--ext-bar", type=float, default=DEFAULT_DECODER_CFG["ext_bar"],
                    help="Extension bar cutoff (default %(default)s)")
    ap.add_argument("--ngram-weight", type=float, default=DEFAULT_DECODER_CFG["ngram_weight"],
                    help="L2 n-gram bonus weight (default %(default)s)")
    ap.add_argument("--ctx-size", type=int, default=2048, help="llama-server ctx size (default 2048)")
    ap.add_argument("--n-parallel", type=int, default=2, help="llama-server parallel KV slots (default 2)")
    ap.add_argument("--n-threads", type=int, default=2, help="llama-server CPU threads (default 2)")
    ap.add_argument("--flash-attn", default="on", choices=("on", "off", "auto"), help="Flash attention mode")
    ap.add_argument(
        "--scrub-history",
        type=Path,
        default=None,
        help="Explicitly scrub sensitive lines from the given JSONL history file (atomic 0600) and exit",
    )
    ap.add_argument(
        "--idle-unload-sec",
        type=float,
        default=DEFAULT_IDLE_UNLOAD_SEC,
        help="Unload llama-server after N idle seconds (0 disables; default 900)",
    )
    ap.add_argument("--llama-log", type=Path, default=None, help="Optional llama-server log path")
    args = ap.parse_args(argv)

    if args.scrub_history is not None:
        kept, dropped = scrub_history_file(args.scrub_history)
        sys.stdout.write(f"[ai_daemon] scrubbed {args.scrub_history}: kept={kept} dropped={dropped}\n")
        return 0

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        sys.stderr.write(f"[ai_daemon] refusing non-loopback bind host: {args.host}\n")
        return 2

    model_path = select_auto_model_path() if str(args.model).strip().lower() == "auto" else Path(args.model)
    llama_log = args.llama_log or (args.history.parent / "llama_server.log" if args.history else None)
    llama_port = args.llama_port
    if llama_port == 0:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            llama_port = listener.getsockname()[1]
    if not 0 < llama_port < 65536:
        ap.error("Invalid llama-server port")
    llama = LocalLlamaServer(
        model_path=model_path,
        port=llama_port,
        n_gpu_layers=args.n_gpu_layers,
        api_key=secrets.token_urlsafe(32) if ai_resources.BUNDLED or args.llama_port == 0 else None,
        ctx_size=args.ctx_size,
        n_parallel=args.n_parallel,
        n_threads=args.n_threads,
        flash_attn="auto" if args.n_gpu_layers == 0 else args.flash_attn,
        log_path=llama_log,
    )
    state = DaemonState(
        model_path=model_path,
        corpus_path=None if ai_resources.BUNDLED else args.corpus,
        history_path=args.history,
        default_threshold=args.threshold,
        llama_server=llama,
        idle_unload_sec=args.idle_unload_sec,
        decoder_cfg={
            "beam_width": args.beam_width,
            "n_predict": args.n_predict,
            "ext_bar": args.ext_bar,
            "ngram_weight": args.ngram_weight,
        },
    )

    server = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    server.daemon_threads = True

    stop_event = threading.Event()

    def _handle_signal(signum, _frame):
        sys.stderr.write(f"[ai_daemon] received signal {signum}, shutting down...\n")
        sys.stderr.flush()
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    # Start llama-server in a background thread so /health responds immediately with ready: false while loading.
    def _boot():
        try:
            state.initialize(start_llama=True)
            sys.stderr.write(
                f"[ai_daemon] ready on http://{args.host}:{args.port} "
                f"(model={state.model_name}, llama=127.0.0.1:{llama_port})\n"
            )
            sys.stderr.flush()
        except Exception as exc:
            sys.stderr.write(f"[ai_daemon] boot failed: {exc}\n")
            sys.stderr.flush()
            stop_event.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    boot_thread = threading.Thread(target=_boot, daemon=True)
    boot_thread.start()

    # Background idle watchdog: checks every 30s and unloads llama-server after idle_unload_sec.
    def _idle_watchdog():
        while not stop_event.wait(30.0):
            try:
                state.maybe_idle_unload()
            except Exception as exc:
                sys.stderr.write(f"[ai_daemon] idle watchdog error: {exc}\n")
                sys.stderr.flush()

    if args.idle_unload_sec > 0:
        threading.Thread(target=_idle_watchdog, daemon=True).start()

    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
        llama.stop()

    return 0 if not stop_event.is_set() or state.is_ready() else 1


if __name__ == "__main__":
    sys.exit(main())
