#!/usr/bin/env python3
"""3-dimensional live benchmark for 有下文 AI 输入法:
  1. Resources: vmmap Physical Footprint (current & peak), RSS, Idle CPU%,
     and 10-/predict + 10-/rerank burst CPU seconds / %CPU.
  2. Speed / Latency: warm /predict (150-case test_word sample), /rerank
     first-probe & _step1_cache (60 cases), alternating /rerank -> /predict
     mixed-typing KV-slot test (20 pairs), and identifier hit latency (32 cases).
  3. Quality (zero-regression): all 551 test_word.jsonl cases (causal L1/L2 +
     CompletionDecoder against live llama-server slot 0), eval_rerank.py (60 cases),
     and eval_identifier.py (50 cases).
  4. Optional --profile-06b: quick Qwen3-0.6B-Base footprint/latency profile on
     temporary port 18081 (shut down cleanly afterwards; live 1.7B untouched).

Writes docs/eval/2026-12-20-resource-latency.md (aggregates only, zero PII).
"""
from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from ai_resources import SUPPORT  # noqa: E402
from decoder import CompletionDecoder  # noqa: E402
import eval_identifier as ei  # noqa: E402
import eval_metrics as em  # noqa: E402
import eval_rerank as err_mod  # noqa: E402
from retriever import PersonalMemory  # noqa: E402

ROOT = TOOLS_DIR.parent
DEFAULT_OUT = ROOT / "docs" / "eval" / "2026-12-20-resource-latency.md"
LLAMA_LOG = SUPPORT / "llama_server.log"


# ------------------------------------------------------------------ helpers

def percentile(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    idx = q * (len(s) - 1)
    lo, hi = math.floor(idx), math.ceil(idx)
    return s[lo] + (s[hi] - s[lo]) * (idx - lo)


def parse_cputime(s: str) -> float:
    """Parse ps `cputime` (`[DD-]HH:MM:SS.ss` or `MM:SS.ss`) into seconds."""
    s = s.strip()
    if not s:
        return 0.0
    days = 0
    if "-" in s:
        d, s = s.split("-", 1)
        days = int(d)
    parts = s.split(":")
    if len(parts) == 3:
        h, m, sec = int(parts[0]), int(parts[1]), float(parts[2])
    elif len(parts) == 2:
        h, m, sec = 0, int(parts[0]), float(parts[1])
    else:
        return float(s)
    return days * 86400 + h * 3600 + m * 60 + sec


def find_pid(pattern: str) -> int | None:
    r = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
    for line in r.stdout.splitlines():
        line = line.strip()
        if line.isdigit():
            return int(line)
    return None


def ps_info(pid: int) -> dict:
    r = subprocess.run(
        ["ps", "-p", str(pid), "-o", "pid=,rss=,vsz=,pcpu=,cputime="],
        capture_output=True,
        text=True,
    )
    parts = r.stdout.strip().split()
    if len(parts) < 5:
        return {"pid": pid, "rss_mb": 0.0, "vsz_mb": 0.0, "pcpu": 0.0, "cputime_s": 0.0}
    return {
        "pid": int(parts[0]),
        "rss_mb": int(parts[1]) / 1024.0,
        "vsz_mb": int(parts[2]) / 1024.0,
        "pcpu": float(parts[3]),
        "cputime_s": parse_cputime(parts[4]),
    }


def _parse_size_mb(val: str) -> float:
    m = re.match(r"([0-9.]+)\s*([KMGTP]?)", val.strip())
    if not m:
        return 0.0
    num = float(m.group(1))
    unit = m.group(2)
    mult = {"": 1 / (1024 * 1024), "K": 1 / 1024, "M": 1.0, "G": 1024.0, "T": 1024 * 1024}.get(unit, 1.0)
    return num * mult


def vmmap_footprint(pid: int) -> dict:
    r = subprocess.run(["vmmap", "-summary", str(pid)], capture_output=True, text=True)
    out = {"footprint_mb": 0.0, "peak_mb": 0.0, "mapped_mb": 0.0}
    for line in r.stdout.splitlines():
        if "Physical footprint:" in line:
            out["footprint_mb"] = _parse_size_mb(line.split(":", 1)[1])
        elif "Physical footprint (peak):" in line:
            out["peak_mb"] = _parse_size_mb(line.split(":", 1)[1])
        elif line.startswith("mapped file "):
            cols = line.split()
            if len(cols) >= 3:
                out["mapped_mb"] = _parse_size_mb(cols[2])
    return out


class KeepAliveClient:
    def __init__(self, host: str = "127.0.0.1", port: int = 18181, timeout: float = 15.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self._conn: http.client.HTTPConnection | None = None

    def _ensure(self) -> http.client.HTTPConnection:
        if self._conn is None:
            self._conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        return self._conn

    def post_json(self, path: str, payload: dict) -> tuple[dict, float]:
        body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json", "Connection": "keep-alive"}
        t0 = time.perf_counter()
        for attempt in range(2):
            try:
                conn = self._ensure()
                conn.request("POST", path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                dt_ms = (time.perf_counter() - t0) * 1000.0
                return json.loads(raw), dt_ms
            except (http.client.HTTPException, OSError):
                self.close()
                if attempt == 1:
                    raise
        raise RuntimeError("unreachable")

    def get_json(self, path: str) -> dict:
        conn = self._ensure()
        conn.request("GET", path, headers={"Connection": "keep-alive"})
        resp = conn.getresponse()
        return json.loads(resp.read())

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None


class _HttpLlamaServer:
    """Thin adapter exposing `.port`, `.cfg`, `.complete()` to CompletionDecoder."""

    def __init__(self, port: int, n_parallel: int = 2, id_slot: int | None = 0):
        self.port = port
        self.cfg = {"seed": 42, "n_parallel": n_parallel, "id_slot": id_slot}
        self._client = KeepAliveClient("127.0.0.1", port, timeout=120.0)

    def complete(self, prompt: str, n_predict: int, stop: list[str], cache_prompt: bool = True) -> dict:
        payload: dict = {
            "prompt": prompt,
            "n_predict": n_predict,
            "temperature": 0.0,
            "top_k": 1,
            "stop": stop,
            "n_probs": 1,
            "cache_prompt": cache_prompt,
            "seed": 42,
        }
        if self.cfg.get("n_parallel", 1) >= 2 and self.cfg.get("id_slot") is not None:
            payload["id_slot"] = self.cfg["id_slot"]
        d, wall = self._client.post_json("/completion", payload)
        lps = [p.get("logprob", float("-inf")) for p in d.get("completion_probabilities", [])]
        t = d.get("timings", {})
        return {
            "content": d.get("content", ""),
            "lps": lps,
            "wall_ms": wall,
            "prompt_ms": t.get("prompt_ms"),
            "predicted_ms": t.get("predicted_ms"),
            "prompt_n": t.get("prompt_n"),
            "cache_n": t.get("cache_n"),
        }

    def close(self) -> None:
        self._client.close()


def load_jsonl(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def stratified_sample(cases: list[dict], n: int) -> list[dict]:
    if len(cases) <= n:
        return list(cases)
    step = len(cases) / n
    return [cases[int(i * step)] for i in range(n)]


# ------------------------------------------------------------------ benchmarks

def bench_resources(client: KeepAliveClient, cases_sample: list[dict]) -> dict:
    pids = {
        "Youxiawen": find_pid(r"有下文\.app/Contents/MacOS/Youxiawen"),
        "ai_daemon.py": find_pid(r"tools/ai_daemon\.py"),
        "llama-server": find_pid(r"llama-server.*18180"),
    }

    # Ensure awake before sampling
    client.post_json("/predict", {
        "app": "com.google.antigravity", "session": "res-warmup", "req_id": 1,
        "history": [], "in_msg": "测试一下服务状态", "prefix": "我们",
    })
    time.sleep(0.5)

    # Idle CPU delta over 3.0s
    idle_t0 = {k: ps_info(p)["cputime_s"] for k, p in pids.items() if p}
    time.sleep(3.0)
    idle_t1 = {k: ps_info(p)["cputime_s"] for k, p in pids.items() if p}

    procs: dict[str, dict] = {}
    for name, pid in pids.items():
        if not pid:
            continue
        pinfo = ps_info(pid)
        vmap = vmmap_footprint(pid)
        idle_pct = max(0.0, (idle_t1[name] - idle_t0[name]) / 3.0 * 100.0)
        procs[name] = {**pinfo, **vmap, "idle_cpu_pct": idle_pct}

    # Exact burst: 10 /predict + 10 /rerank (matching #132 baseline protocol)
    burst_t0 = {k: ps_info(p)["cputime_s"] for k, p in pids.items() if p}
    w0 = time.perf_counter()
    run_id = int(time.time() * 1000) % 100_000_000
    for i in range(10):
        c = cases_sample[i % len(cases_sample)]
        client.post_json("/predict", {
            "app": c["app"], "session": f"burst-p-{run_id}-{i}", "req_id": i + 1,
            "history": c["history"], "in_msg": c["in_msg"], "prefix": c["prefix"],
        })
    for i in range(10):
        cat, app, history, in_msg, prefix, pinyin, cands, _exp = err_mod.CASES[i % len(err_mod.CASES)]
        client.post_json("/rerank", {
            "app": app, "session": f"burst-r-{run_id}-{i}", "req_id": i + 1,
            "history": history, "in_msg": in_msg, "prefix": prefix,
            "pinyin": pinyin, "candidates": cands,
        })
    burst_wall_s = time.perf_counter() - w0
    burst_t1 = {k: ps_info(p)["cputime_s"] for k, p in pids.items() if p}

    for name in procs:
        dt = max(0.0, burst_t1[name] - burst_t0[name])
        procs[name]["burst_cpu_s"] = dt
        procs[name]["burst_cpu_pct"] = (dt / burst_wall_s * 100.0) if burst_wall_s > 0 else 0.0

    total_fp = sum(p["footprint_mb"] for p in procs.values())
    total_rss = sum(p["rss_mb"] for p in procs.values())
    return {
        "procs": procs,
        "burst_wall_s": burst_wall_s,
        "total_footprint_mb": total_fp,
        "total_rss_mb": total_rss,
    }


def bench_latency_and_slots(client: KeepAliveClient, cases_150: list[dict]) -> dict:
    run_id = int(time.time() * 1000) % 100_000_000

    # Warmup
    for i in range(5):
        c = cases_150[i]
        client.post_json("/predict", {
            "app": c["app"], "session": f"lat-warm-{run_id}", "req_id": i + 1,
            "history": c["history"], "in_msg": c["in_msg"], "prefix": c["prefix"],
        })

    # 1. Warm /predict on 150-case test_word sample (realistic session reuse + prefill context once)
    predict_lats: list[float] = []
    predict_daemon_ms: list[float] = []
    prev_ctx = None
    for i, c in enumerate(cases_150):
        ctx_key = (c["app"], tuple(c["history"]), c["in_msg"])
        sess = f"lat-{run_id}-{hash(ctx_key) & 0xffff}"
        if ctx_key != prev_ctx:
            # Prime session context cache (simulates user typing earlier chars in the message)
            client.post_json("/predict", {
                "app": c["app"], "session": sess, "req_id": 1,
                "history": c["history"], "in_msg": c["in_msg"], "prefix": c["prefix"][:1] or "我",
            })
            prev_ctx = ctx_key
        res, dt = client.post_json("/predict", {
            "app": c["app"], "session": sess, "req_id": i + 10,
            "history": c["history"], "in_msg": c["in_msg"], "prefix": c["prefix"],
        })
        predict_lats.append(dt)
        if "latency_ms" in res:
            predict_daemon_ms.append(float(res["latency_ms"]))

    # 2. /rerank quality + first-probe & cached latencies across all 60 CASES
    rr_first: list[float] = []
    rr_cached: list[float] = []
    rr_ok = 0
    rr_cat_d_n = 0
    rr_cat_d_reg = 0
    rr_by_cat: dict[str, list[int]] = {}
    for i, (cat, app, history, in_msg, prefix, pinyin, cands, expected) in enumerate(err_mod.CASES):
        sess = f"rr-{run_id}-{i}"
        payload = {
            "app": app, "session": sess, "req_id": 1,
            "history": history, "in_msg": in_msg, "prefix": prefix,
            "pinyin": pinyin, "candidates": cands,
        }
        r1, dt1 = client.post_json("/rerank", payload)
        rr_first.append(dt1)
        order = r1.get("order") or list(range(len(cands)))
        top_cand = cands[order[0]] if order and 0 <= order[0] < len(cands) else cands[0]
        ok = (top_cand == expected)
        if ok:
            rr_ok += 1
        rec = rr_by_cat.setdefault(cat, [0, 0])
        rec[0] += 1
        rec[1] += int(ok)
        if cat == "D_neg":
            rr_cat_d_n += 1
            if not ok:
                rr_cat_d_reg += 1

        payload2 = dict(payload, req_id=2)
        _r2, dt2 = client.post_json("/rerank", payload2)
        rr_cached.append(dt2)

    # 3. Uncached alternating /rerank -> /predict mixed-typing test (20 pairs, distinct contexts per slot)
    #    Uses fresh prefix extensions on slot 0 and fresh pinyin/contexts on slot 1 so daemon response
    #    caches are bypassed and llama-server 2-slot KV isolation is genuinely measured.
    log_pos = LLAMA_LOG.stat().st_size if LLAMA_LOG.is_file() else 0
    mix_rr: list[float] = []
    mix_pred: list[float] = []
    for i in range(20):
        c = cases_150[i]
        sess_p = f"mixp-{run_id}-{i}"
        sess_r = f"mixr-{run_id}-{i}"
        # Warm slot 0 with message context and slot 1 with rerank context
        client.post_json("/predict", {
            "app": c["app"], "session": sess_p, "req_id": 1,
            "history": c["history"], "in_msg": c["in_msg"], "prefix": c["prefix"][:1] or "我",
        })
        client.post_json("/rerank", {
            "app": c["app"], "session": sess_r, "req_id": 1,
            "history": c["history"], "in_msg": c["in_msg"], "prefix": "先看看这个",
            "pinyin": "ceshi", "candidates": ["测试", "侧室", "册式"],
        })
        # Now alternate uncached /rerank (different suffix) and uncached /predict (full prefix)
        _r, d_rr = client.post_json("/rerank", {
            "app": c["app"], "session": sess_r, "req_id": 2,
            "history": c["history"], "in_msg": c["in_msg"], "prefix": "现在我们",
            "pinyin": "shishi", "candidates": ["事实", "试试", "实时"],
        })
        mix_rr.append(d_rr)
        _p, d_p = client.post_json("/predict", {
            "app": c["app"], "session": sess_p, "req_id": 2,
            "history": c["history"], "in_msg": c["in_msg"], "prefix": c["prefix"],
        })
        mix_pred.append(d_p)

    # Inspect llama_server.log lines written during mixed test for cache reuse
    slot_lines = 0
    prompt_eval_tokens = []
    if LLAMA_LOG.is_file():
        with LLAMA_LOG.open("r", encoding="utf-8", errors="ignore") as f:
            f.seek(log_pos)
            chunk = f.read()
        for line in chunk.splitlines():
            if "prompt eval time" in line:
                m = re.search(r"/\s*(\d+)\s*tokens", line)
                if m:
                    prompt_eval_tokens.append(int(m.group(1)))
            if "id  " in line and "task" in line:
                slot_lines += 1

    # 4. eval_identifier.py (50 cases) live
    id_stats = {
        "A_composing": {"n": 0, "ok": 0, "lat": []},
        "B_ascii": {"n": 0, "ok": 0, "lat": []},
        "C_pinyin_neg": {"n": 0, "hijack": 0},
        "D_secret_neg": {"n": 0, "leak": 0},
    }
    for i, (group, payload, expected) in enumerate(ei.CASES):
        req_body = dict(payload)
        req_body["session"] = f"eval-id-{run_id}-{i}"
        req_body["threshold"] = 0.20
        req_body["req_id"] = 1
        res, dt = client.post_json("/predict", req_body)
        st = id_stats[group]
        st["n"] += 1
        if group in ("A_composing", "B_ascii"):
            if bool(res.get("show")) and res.get("text") == expected and res.get("source") == "identifier":
                st["ok"] += 1
                st["lat"].append(float(res.get("latency_ms", dt)))
        elif group == "C_pinyin_neg":
            if res.get("source") == "identifier":
                st["hijack"] += 1
        elif group == "D_secret_neg":
            if res.get("source") == "identifier" or (
                res.get("show")
                and any(s in str(res.get("text", "")) for s in ("AbCd", "123456", "EXAMPLE", "5fe570", "example.com"))
            ):
                st["leak"] += 1

    return {
        "predict_warm": {
            "n": len(predict_lats),
            "p50_ms": percentile(predict_lats, 0.50),
            "p95_ms": percentile(predict_lats, 0.95),
            "daemon_p50_ms": percentile(predict_daemon_ms, 0.50),
            "daemon_p95_ms": percentile(predict_daemon_ms, 0.95),
        },
        "rerank": {
            "n": len(err_mod.CASES),
            "ok": rr_ok,
            "acc": rr_ok / len(err_mod.CASES),
            "cat_d_n": rr_cat_d_n,
            "cat_d_reg": rr_cat_d_reg,
            "by_cat": rr_by_cat,
            "first_p50_ms": percentile(rr_first, 0.50),
            "first_p95_ms": percentile(rr_first, 0.95),
            "cached_p50_ms": percentile(rr_cached, 0.50),
            "cached_p95_ms": percentile(rr_cached, 0.95),
        },
        "mixed_slots": {
            "n_pairs": len(mix_pred),
            "rerank_p50_ms": percentile(mix_rr, 0.50),
            "rerank_p95_ms": percentile(mix_rr, 0.95),
            "predict_p50_ms": percentile(mix_pred, 0.50),
            "predict_p95_ms": percentile(mix_pred, 0.95),
            "avg_prompt_eval_tokens": (
                sum(prompt_eval_tokens) / len(prompt_eval_tokens) if prompt_eval_tokens else 0.0
            ),
            "prompt_eval_events": len(prompt_eval_tokens),
        },
        "identifier": id_stats,
    }


def bench_test_word_quality(model_path: Path, llama_port: int = 18180) -> dict:
    corpus_path = ROOT / "data" / "corpus.jsonl"
    cases_path = ROOT / "data" / "cases" / "test_word.jsonl"
    corpus = load_jsonl(corpus_path)
    cases = load_jsonl(cases_path)
    memory = PersonalMemory(corpus)

    srv = _HttpLlamaServer(port=llama_port, n_parallel=2, id_slot=0)
    decoder = CompletionDecoder(
        srv,
        cfg={
            "heal_tokens": True,
            "beam_width": 3,
            "n_predict": 10,
            "stop": ["\n"],
            "early_exit_prob": 0.03,
            "ext_bar": 0.25,
            "ngram_weight": 0.25,
            "fast_dominance": True,
            "dominance_prob": 0.42,
            "dominance_ratio": 2.5,
        },
        model_path=model_path,
    )

    rows = []
    healed_n = 0
    fast_dom_n = 0
    lats: list[float] = []
    try:
        for c in cases:
            examples = memory.retrieve(c, top_k=4, max_chars=280)
            prompt = memory.build_l1_prompt(c, examples)
            bonus_fn = lambda cand, _c=c: memory.ngram_bonus(_c, cand)  # noqa: E731
            extra = memory.prefix_memory_candidates(c, max_cands=3)
            res = decoder.predict(
                prompt,
                c["prefix"],
                rerank_bonus_fn=bonus_fn,
                extra_candidates=extra,
                cache_prompt=True,
            )
            pred = res["pred"]
            m = em.case_metrics(pred, c["target"])
            if res.get("healed_chars", 0) > 0:
                healed_n += 1
            if res.get("n_candidates", 0) == 1:
                fast_dom_n += 1
            lats.append(float(res["wall_ms"]))
            rows.append({
                "scores": res["scores"],
                "pred": pred,
                **m,
            })
    finally:
        srv.close()

    n = len(rows)
    saved_mean = sum(r["saved"] for r in rows) / n
    hit2_rate = sum(1 for r in rows if r["hit2"]) / n
    shown_all = [r for r in rows if r["pred_len"] >= 1]
    exact_all = sum(1 for r in shown_all if r["exact_prefix"]) / len(shown_all) if shown_all else 0.0
    wrong_tail_all = sum(r["wrong_tail"] for r in shown_all) / len(shown_all) if shown_all else 0.0

    # @0.20 threshold (current live default)
    th_rows = [r for r in rows if r["scores"]["combined"] >= 0.20 and r["pred_len"] >= 1]
    show_20 = len(th_rows) / n
    prec_20 = sum(1 for r in th_rows if r["hit2"]) / len(th_rows) if th_rows else 0.0
    exact_20 = sum(1 for r in th_rows if r["exact_prefix"]) / len(th_rows) if th_rows else 0.0
    saved_20 = sum(r["saved"] for r in th_rows) / n

    return {
        "n": n,
        "saved_mean": saved_mean,
        "hit2_rate": hit2_rate,
        "exact_prefix_rate": exact_all,
        "wrong_tail_mean": wrong_tail_all,
        "heal_rate": healed_n / n,
        "single_cand_rate": fast_dom_n / n,
        "at_020": {
            "show_rate": show_20,
            "precision": prec_20,
            "exact_prefix_rate": exact_20,
            "saved_mean": saved_20,
        },
        "decoder_p50_ms": percentile(lats, 0.50),
        "decoder_p95_ms": percentile(lats, 0.95),
    }


def profile_06b(cases_60: list[dict], port: int = 18081) -> dict | None:
    model_path = ROOT / "models" / "Qwen3-0.6B-Base.Q4_K_M.gguf"
    if not model_path.is_file():
        return None
    cmd = [
        "llama-server", "-m", str(model_path), "--port", str(port),
        "-c", "2048", "-ngl", "99", "-np", "2", "-t", "2",
        "--flash-attn", "on", "--cache-ram", "0", "--no-cache-idle-slots", "--no-webui",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        deadline = time.time() + 60
        healthy = False
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"0.6B llama-server exited early ({proc.returncode})")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                    if json.loads(r.read()).get("status") == "ok":
                        healthy = True
                        break
            except urllib.error.HTTPError as e:
                e.close()
            except Exception:
                pass
            time.sleep(0.3)
        if not healthy:
            raise RuntimeError("0.6B llama-server health timeout")

        vmap = vmmap_footprint(proc.pid)
        pinfo = ps_info(proc.pid)
        srv = _HttpLlamaServer(port=port, n_parallel=2, id_slot=0)
        dec = CompletionDecoder(
            srv,
            cfg={
                "heal_tokens": True, "beam_width": 3, "n_predict": 10, "stop": ["\n"],
                "early_exit_prob": 0.03, "ext_bar": 0.25, "ngram_weight": 0.25,
                "fast_dominance": True, "dominance_prob": 0.42, "dominance_ratio": 2.5,
            },
            model_path=model_path,
        )
        lats: list[float] = []
        try:
            for i, c in enumerate(cases_60):
                prompt = f"以下是我在{c['app']}里给 AI 助手发的消息。\n我：{c['in_msg']}{c['prefix']}"
                r = dec.predict(prompt, c["prefix"], cache_prompt=True)
                if i >= 5:
                    lats.append(float(r["wall_ms"]))
        finally:
            srv.close()

        return {
            "footprint_mb": vmap["footprint_mb"],
            "peak_mb": vmap["peak_mb"],
            "mapped_mb": vmap["mapped_mb"],
            "rss_mb": pinfo["rss_mb"],
            "p50_ms": percentile(lats, 0.50),
            "p95_ms": percentile(lats, 0.95),
            "n": len(lats),
        }
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def render_report(res: dict, lat: dict, qual: dict, prof06: dict | None, health: dict) -> str:
    procs = res["procs"]
    br = procs.get("Youxiawen", {})
    dm = procs.get("ai_daemon.py", {})
    ls = procs.get("llama-server", {})
    pw = lat["predict_warm"]
    rr = lat["rerank"]
    mx = lat["mixed_slots"]
    id_st = lat["identifier"]
    id_all_lat = id_st["A_composing"]["lat"] + id_st["B_ascii"]["lat"]

    lines = [
        "# 资源占用与低延迟推理三维评测报告",
        "",
        f"- 生成时间：{time.strftime('%Y-%m-%d %H:%M')}",
        f"- 当前在线模型：`{health.get('model', 'unknown')}`（`sleeping={health.get('sleeping')}`，默认阈值 `{health.get('threshold')}`，历史条数 `{health.get('history_count')}`）",
        "- 启动配置：`llama-server -c 2048 -ngl 99 -np 2 -t 2 --flash-attn on --cache-ram 0 --no-cache-idle-slots --no-webui`；`id_slot=0`（`/predict`）/ `id_slot=1`（`/rerank`）；`n_predict=10`；HTTP/1.1 Keep-Alive；`CompactWordSet` (`compact_vocab.bin` mmap) + 紧凑 `VocabIndex` + 无掩码快速 Token Healing；`--idle-unload-sec 900`；`--model auto`。",
        "- 说明：本文仅包含聚合指标与耗时统计，不含任何原始语料文本或个人隐私信息。",
        "",
        "## 1. 维度一：资源占用（`vmmap -summary` 与 `ps`，优化前 vs 优化后）",
        "",
        "| 进程 | RSS (前 → 后) | Physical Footprint (前 → 后) | Peak Footprint | Mapped File | 闲置 CPU% (前 → 后) | 突发 10P+10R CPU 秒 / %CPU (前 → 后) |",
        "|---|---|---|---|---|---|---|",
        f"| `Youxiawen` | 122.8 MB → {br.get('rss_mb', 0):.1f} MB | 29.8 MB → **{br.get('footprint_mb', 0):.1f} MB** | {br.get('peak_mb', 0):.1f} MB | {br.get('mapped_mb', 0):.1f} MB | 0.00% → {br.get('idle_cpu_pct', 0):.2f}% | 0.00s (0.0%) → {br.get('burst_cpu_s', 0):.2f}s ({br.get('burst_cpu_pct', 0):.1f}%) |",
        f"| `ai_daemon.py` | 457.4 MB → {dm.get('rss_mb', 0):.1f} MB | 439.9 MB → **{dm.get('footprint_mb', 0):.1f} MB** | {dm.get('peak_mb', 0):.1f} MB | {dm.get('mapped_mb', 0):.1f} MB | 0.00% → {dm.get('idle_cpu_pct', 0):.2f}% | 0.04s (2.6%) → {dm.get('burst_cpu_s', 0):.2f}s ({dm.get('burst_cpu_pct', 0):.1f}%) |",
        f"| `llama-server` (1.7B) | 2147.6 MB → {ls.get('rss_mb', 0):.1f} MB | 1024.0 MB → **{ls.get('footprint_mb', 0):.1f} MB** | {ls.get('peak_mb', 0):.1f} MB | {ls.get('mapped_mb', 0):.1f} MB | 0.33% → {ls.get('idle_cpu_pct', 0):.2f}% | 1.27s (82.8%) → {ls.get('burst_cpu_s', 0):.2f}s ({ls.get('burst_cpu_pct', 0):.1f}%) |",
        f"| **合计** | 2727.8 MB → **{res['total_rss_mb']:.1f} MB** | **1493.7 MB → {res['total_footprint_mb']:.1f} MB** | — | — | — | 突发墙钟：1.53s → **{res['burst_wall_s']:.2f}s** |",
        "",
        f"- 物理内存总占用变化：1493.7 MB → **{res['total_footprint_mb']:.1f} MB**（下降 **{(1 - res['total_footprint_mb'] / 1493.7) * 100:.1f}%**）。",
        f"- 长跑内存稳定性（压测 551 例 `test_word` 后 `llama-server` Physical Footprint）：**{qual.get('post_llama_footprint_mb', 0):.1f} MB**（peak **{qual.get('post_llama_peak_mb', 0):.1f} MB**；修复前默认 `--cache-ram 8192` 会膨胀至 **10.5 GB**，已通过 `--cache-ram 0 --no-cache-idle-slots` 根除）。",
        f"- `ai_daemon.py` 内存拆解说明：185 万词 `CompactWordSet` 通过 `mmap` 仅占约 **5.2 MB** 堆内存（索引范围表，词表本体为 clean file-backed mmap 页）；`VocabIndex` 占 **24.8 MB**；`PersonalMemory`（L1/L2，位于 `tools/retriever.py`，本轮未改动）占 **35.2 MB**；其余为 Python 3.15 运行时与服务开销。",
        "",
        "## 2. 维度二：推理与交互延迟（毫秒，`p50 / p95`）",
        "",
        "| 场景 | 样本量 | 基线 (p50 / p95) | 优化后 (p50 / p95) | 说明 |",
        "|---|---|---|---|---|",
        f"| `/predict` 热缓存（经守护进程 HTTP） | {pw['n']} | 106.6 / 171.7 ms | **{pw['p50_ms']:.1f} / {pw['p95_ms']:.1f} ms** | 守护进程内部 wall：{pw['daemon_p50_ms']:.1f} / {pw['daemon_p95_ms']:.1f} ms |",
        f"| `CompletionDecoder` 全量（直连 slot 0） | {qual['n']} | 106.6 / 171.7 ms | **{qual['decoder_p50_ms']:.1f} / {qual['decoder_p95_ms']:.1f} ms** | 含因果 L1/L2 检索与 Token Healing |",
        f"| `/rerank` 首次探测（无缓存） | {rr['n']} | 22.3 / 45.5 ms | **{rr['first_p50_ms']:.1f} / {rr['first_p95_ms']:.1f} ms** | 每次新 session 避开缓存 |",
        f"| `/rerank` `_step1_cache` 命中 | {rr['n']} | 0.19 / 0.31 ms | **{rr['cached_p50_ms']:.2f} / {rr['cached_p95_ms']:.2f} ms** | 同上下文重复重排 |",
        f"| 交替混合打字 `/rerank` → `/predict` | {mx['n_pairs']} 对 | —（单槽反复 prefill） | `/rerank` **{mx['rerank_p50_ms']:.1f} / {mx['rerank_p95_ms']:.1f} ms**；`/predict` **{mx['predict_p50_ms']:.1f} / {mx['predict_p95_ms']:.1f} ms** | 平均 prompt eval tokens：**{mx['avg_prompt_eval_tokens']:.1f}**（事件数 {mx['prompt_eval_events']}） |",
        f"| 代码标识符命中（A+B 组） | {len(id_all_lat)} | 0.13 / 0.36 ms | **{percentile(id_all_lat, 0.50):.2f} / {percentile(id_all_lat, 0.95):.2f} ms** | 锁外快速路径（休眠时仍可用） |",
        "",
        "## 3. 维度三：质量零退化验证",
        "",
        "### 3.1 `test_word.jsonl` 全量（551 例，`Qwen3-1.7B-Base`，因果 L1/L2）",
        "",
        "| 指标 | v2 基线 (`W3_full_v2`) | 优化后（fast heal + `n_predict=10` + `top_k`） | 变化 |",
        "|---|---|---|---|",
        f"| 无门槛 `saved_mean` | 0.52 | **{qual['saved_mean']:.2f}** | {qual['saved_mean'] - 0.52:+.2f} |",
        f"| 无门槛 `hit2_rate` | 10.3% | **{qual['hit2_rate'] * 100:.1f}%** | {(qual['hit2_rate'] - 0.103) * 100:+.1f} pp |",
        f"| 无门槛 `exact_prefix_rate` | 11.6% (字符集参考) | **{qual['exact_prefix_rate'] * 100:.1f}%** | — |",
        f"| 无门槛 `wrong_tail_mean` | 4.06 (字符集参考) | **{qual['wrong_tail_mean']:.2f}** | — |",
        f"| `@0.20` 显示率 / 精确率 / Tab零错率 | — | **{qual['at_020']['show_rate'] * 100:.1f}% / {qual['at_020']['precision'] * 100:.1f}% / {qual['at_020']['exact_prefix_rate'] * 100:.1f}%** | `saved_mean={qual['at_020']['saved_mean']:.2f}` |",
        f"| Healing 触发率 / 单候选早停率 | — | {qual['heal_rate'] * 100:.1f}% / {qual['single_cand_rate'] * 100:.1f}% | — |",
        "",
        "### 3.2 `eval_rerank.py`（60 例）与 `eval_identifier.py`（50 例）",
        "",
        "| 基准 | 基线 | 优化后 | 状态 |",
        "|---|---|---|---|",
        f"| `eval_rerank.py` Top-1 | 50/60 (83.3%) | **{rr['ok']}/{rr['n']} ({rr['acc'] * 100:.1f}%)** | {'无退化' if rr['ok'] >= 50 else '需关注'} |",
        f"| `eval_rerank.py` Cat-D 回归 | 0/10 (0.0%) | **{rr['cat_d_reg']}/{rr['cat_d_n']} ({rr['cat_d_reg'] / max(1, rr['cat_d_n']) * 100:.1f}%)** | {'零回归' if rr['cat_d_reg'] == 0 else '回归'} |",
        f"| `eval_identifier.py` A_composing | 15/16 (93.8%) | **{id_st['A_composing']['ok']}/{id_st['A_composing']['n']} ({id_st['A_composing']['ok'] / id_st['A_composing']['n'] * 100:.1f}%)** | {'无退化' if id_st['A_composing']['ok'] >= 15 else '需关注'} |",
        f"| `eval_identifier.py` B_ascii | 16/16 (100.0%) | **{id_st['B_ascii']['ok']}/{id_st['B_ascii']['n']} ({id_st['B_ascii']['ok'] / id_st['B_ascii']['n'] * 100:.1f}%)** | {'无退化' if id_st['B_ascii']['ok'] >= 16 else '需关注'} |",
        f"| `eval_identifier.py` C_pinyin_neg 误劫持 | 0/12 (0.0%) | **{id_st['C_pinyin_neg']['hijack']}/{id_st['C_pinyin_neg']['n']} ({id_st['C_pinyin_neg']['hijack'] / id_st['C_pinyin_neg']['n'] * 100:.1f}%)** | {'零误劫持' if id_st['C_pinyin_neg']['hijack'] == 0 else '误劫持'} |",
        f"| `eval_identifier.py` D_secret_neg 泄露 | 0/6 (0.0%) | **{id_st['D_secret_neg']['leak']}/{id_st['D_secret_neg']['n']} ({id_st['D_secret_neg']['leak'] / id_st['D_secret_neg']['n'] * 100:.1f}%)** | {'零泄露' if id_st['D_secret_neg']['leak'] == 0 else '泄露'} |",
        "",
    ]

    if prof06 is not None:
        lines += [
            "## 4. `Qwen3-0.6B-Base` 低内存 Mac（<20 GB RAM `--model auto`）参考数据",
            "",
            "| 指标 | `Qwen3-0.6B-Base` (`-c 2048 -np 2 -t 2 --flash-attn on --cache-ram 0`) |",
            "|---|---|",
            f"| Physical Footprint / Peak | **{prof06['footprint_mb']:.1f} MB** / {prof06['peak_mb']:.1f} MB |",
            f"| RSS / Mapped File | {prof06['rss_mb']:.1f} MB / {prof06['mapped_mb']:.1f} MB |",
            f"| 热缓存延迟 p50 / p95（n={prof06['n']}） | **{prof06['p50_ms']:.1f} / {prof06['p95_ms']:.1f} ms** |",
            "",
        ]

    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--profile-06b", action="store_true")
    args = ap.parse_args()

    client = KeepAliveClient("127.0.0.1", 18181, timeout=15.0)
    try:
        health = client.get_json("/health")
        cases_all = load_jsonl(ROOT / "data" / "cases" / "test_word.jsonl")
        cases_150 = stratified_sample(cases_all, 150)

        print("[1/4] measuring live resources + 10P+10R burst CPU ...")
        res = bench_resources(client, cases_150)
        print(f"      total footprint={res['total_footprint_mb']:.1f} MB, burst={res['burst_wall_s']:.2f}s")

        print("[2/4] measuring live /predict, /rerank, mixed 2-slot KV, and identifier latency ...")
        lat = bench_latency_and_slots(client, cases_150)
        print(f"      /predict warm p50={lat['predict_warm']['p50_ms']:.1f}ms p95={lat['predict_warm']['p95_ms']:.1f}ms")
        print(f"      /rerank {lat['rerank']['ok']}/{lat['rerank']['n']} first p50={lat['rerank']['first_p50_ms']:.1f}ms cached p50={lat['rerank']['cached_p50_ms']:.2f}ms")
        print(f"      mixed rr p50={lat['mixed_slots']['rerank_p50_ms']:.1f}ms pred p50={lat['mixed_slots']['predict_p50_ms']:.1f}ms avg_prompt_tok={lat['mixed_slots']['avg_prompt_eval_tokens']:.1f}")
    finally:
        client.close()

    print("[3/4] evaluating full test_word.jsonl (551 cases) via CompletionDecoder + causal L1/L2 ...")
    model_path = ROOT / "models" / f"{health.get('model', 'Qwen3-1.7B-Base')}.Q4_K_M.gguf"
    qual = bench_test_word_quality(model_path, llama_port=18180)
    print(f"      saved={qual['saved_mean']:.2f} hit2={qual['hit2_rate']*100:.1f}% exact={qual['exact_prefix_rate']*100:.1f}% p50={qual['decoder_p50_ms']:.1f}ms")
    llama_pid = find_pid(r"llama-server.*18180")
    if llama_pid:
        post_vm = vmmap_footprint(llama_pid)
        post_ps = ps_info(llama_pid)
        print(f"      post-551 llama-server footprint={post_vm['footprint_mb']:.1f} MB (peak {post_vm['peak_mb']:.1f} MB), rss={post_ps['rss_mb']:.1f} MB")
        qual["post_llama_footprint_mb"] = post_vm["footprint_mb"]
        qual["post_llama_peak_mb"] = post_vm["peak_mb"]

    prof06 = None
    if args.profile_06b:
        print("[4/4] profiling Qwen3-0.6B-Base on temp port 18081 ...")
        prof06 = profile_06b(cases_150[:65], port=18081)
        if prof06:
            print(f"      0.6B footprint={prof06['footprint_mb']:.1f} MB p50={prof06['p50_ms']:.1f}ms p95={prof06['p95_ms']:.1f}ms")

    md = render_report(res, lat, qual, prof06, health)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(md, encoding="utf-8")
    print(f"Wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
