#!/usr/bin/env python3
"""Run continuation accuracy + latency evaluation against local GGUF models via llama-server.

Writes per-case results (private, gitignored) to results/<model>/ and a per-model
metrics summary (aggregates only) to results/<model>/summary.json.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import eval_metrics as em  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- prompts

def build_prompt(case: dict, variant: str) -> str:
    if variant == "bare":
        return case["in_msg"] + case["prefix"]
    if variant == "ctx":
        lines = [f"以下是我在{case['app']}里给 AI 助手发的消息。"]
        lines += [f"我：{h}" for h in case["history"]]
        lines.append(f"我：{case['in_msg']}{case['prefix']}")
        return "\n".join(lines)
    raise ValueError(f"unknown variant {variant}")


def context_only(case: dict, variant: str) -> str:
    """Prompt as it would be cached before the user typed the prefix."""
    full = build_prompt(case, variant)
    return full[: len(full) - len(case["prefix"])]


# ---------------------------------------------------------------- server

class Server:
    def __init__(self, model_path: Path, cfg: dict, extra_args: list[str] | None = None, log: Path | None = None):
        self.model_path = model_path
        self.port = cfg["port"]
        self.cfg = cfg
        self.extra = extra_args or []
        self.log = log
        self.proc: subprocess.Popen | None = None

    def __enter__(self):
        cmd = ["llama-server", "-m", str(self.model_path), "--port", str(self.port),
               "-c", str(self.cfg["ctx_size"]), "-ngl", str(self.cfg["n_gpu_layers"]),
               "-np", "1", "--seed", str(self.cfg["seed"]), "--no-webui", *self.extra]
        out = open(self.log, "w") if self.log else subprocess.DEVNULL
        self.proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT)
        deadline = time.time() + 120
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"llama-server exited early (code {self.proc.returncode}), see {self.log}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2) as r:
                    if json.loads(r.read()).get("status") == "ok":
                        return self
            except (urllib.error.URLError, ConnectionError, json.JSONDecodeError, TimeoutError):
                pass
            time.sleep(0.5)
        self.__exit__(None, None, None)
        raise RuntimeError("llama-server did not become healthy in 120s")

    def __exit__(self, *exc):
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()

    def rss_mb(self) -> float:
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(self.proc.pid)], capture_output=True, text=True)
        return int(out.stdout.strip() or 0) / 1024

    def complete(self, prompt: str, n_predict: int, stop: list[str], cache_prompt: bool = True) -> dict:
        body = json.dumps({
            "prompt": prompt, "n_predict": n_predict, "temperature": 0.0, "top_k": 1,
            "stop": stop, "n_probs": 1, "cache_prompt": cache_prompt, "seed": self.cfg["seed"],
        }).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/completion", data=body,
                                     headers={"Content-Type": "application/json"})
        t0 = time.perf_counter()
        with urllib.request.urlopen(req, timeout=120) as r:
            d = json.loads(r.read())
        wall = (time.perf_counter() - t0) * 1000
        lps = [p.get("logprob", float("-inf")) for p in d.get("completion_probabilities", [])]
        t = d.get("timings", {})
        return {"content": d.get("content", ""), "lps": lps, "wall_ms": wall,
                "prompt_ms": t.get("prompt_ms"), "predicted_ms": t.get("predicted_ms"),
                "prompt_n": t.get("prompt_n"), "cache_n": t.get("cache_n")}


# ---------------------------------------------------------------- runs

def run_accuracy(server: Server, cases: list[dict], variant: str, decode: dict, out_path: Path) -> list[dict]:
    rows = []
    with open(out_path, "w") as f:
        for c in cases:
            r = server.complete(build_prompt(c, variant), decode["n_predict"], decode["stop"])
            pred = em.truncate_prediction(r["content"])
            m = em.case_metrics(pred, c["target"])
            row = {"id": c["id"], "source": c["source"], "kind": c["kind"], "k": c["k"],
                   "raw": r["content"], "pred": pred, "target": c["target"], "lps": r["lps"],
                   "scores": em.scores_from_logprobs(r["lps"]), "wall_ms": r["wall_ms"], **m}
            rows.append(row)
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return rows


def summarize_accuracy(rows: list[dict], thr_cfg: dict, seed: int) -> dict:
    groups = {"all": rows}
    for key in ("source",):
        for v in sorted({r[key] for r in rows}):
            groups[f"{key}={v}"] = [r for r in rows if r[key] == v]
    for kk in sorted({(r["kind"], r["k"]) for r in rows}):
        groups[f"{kk[0]}-k{kk[1]}"] = [r for r in rows if (r["kind"], r["k"]) == kk]
    out = {"groups": {g: em.aggregate(rs) for g, rs in groups.items()}}
    out["ci95"] = {
        "saved_mean": em.bootstrap_ci([r["saved"] for r in rows], seed=seed),
        "hit2_rate": em.bootstrap_ci([float(r["hit2"]) for r in rows], seed=seed),
    }
    n = int(round((thr_cfg["stop"] - thr_cfg["start"]) / thr_cfg["step"])) + 1
    thresholds = [thr_cfg["start"] + i * thr_cfg["step"] for i in range(n)]
    out["auc"] = {k: em.auc(rows, k) for k in ("p_first", "gm2", "gm_all")}
    out["sweeps"] = {k: em.threshold_sweep(rows, k, thresholds) for k in ("p_first", "gm2", "gm_all")}
    out["latency_ms"] = {"p50": em.percentile([r["wall_ms"] for r in rows], 0.5),
                         "p95": em.percentile([r["wall_ms"] for r in rows], 0.95)}
    return out


def run_latency(server: Server, cases: list[dict], decode: dict, lat_cfg: dict, seed: int) -> dict:
    rnd = random.Random(seed)
    sample = rnd.sample(cases, min(lat_cfg["sample_size"], len(cases)))
    n_pred = decode["latency_n_predict"]
    stop = decode["stop"]
    for c in sample[: lat_cfg["warmup"]]:
        server.complete(build_prompt(c, "ctx"), n_pred, stop, cache_prompt=False)
    res = {"cold": [], "warm": [], "backspace": []}
    srv = {"cold": [], "warm": [], "backspace": []}
    for i, c in enumerate(sample):
        full = build_prompt(c, "ctx")
        r = server.complete(full, n_pred, stop, cache_prompt=False)
        res["cold"].append(r["wall_ms"]); srv["cold"].append(r)
        server.complete(context_only(c, "ctx"), 1, stop, cache_prompt=True)   # prime cache
        r = server.complete(full, n_pred, stop, cache_prompt=True)
        res["warm"].append(r["wall_ms"]); srv["warm"].append(r)
        cut = 1 + (i % 2)
        r = server.complete(full[:-cut], n_pred, stop, cache_prompt=True)   # user deleted 1-2 chars
        res["backspace"].append(r["wall_ms"]); srv["backspace"].append(r)

    def stats(xs):
        return {"p50": em.percentile(xs, 0.5), "p95": em.percentile(xs, 0.95)}

    out = {}
    for k in res:
        out[k] = {
            "wall": stats(res[k]),
            "prompt_ms": stats([r["prompt_ms"] or 0 for r in srv[k]]),
            "predicted_ms": stats([r["predicted_ms"] or 0 for r in srv[k]]),
            "prompt_n": stats([r["prompt_n"] or 0 for r in srv[k]]),
            "cache_n": stats([r["cache_n"] or 0 for r in srv[k]]),
        }
    out["n"] = len(sample)
    out["n_predict"] = n_pred
    return out


# ---------------------------------------------------------------- main

def load_cases(path: Path, limit: int) -> list[dict]:
    cases = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
    return cases[:limit] if limit else cases


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", type=Path, default=ROOT / "eval/config.json")
    ap.add_argument("--models", nargs="*", help="model names (default: all in config)")
    ap.add_argument("--sets", nargs="*", default=["dev", "test"])
    ap.add_argument("--variants", nargs="*", default=["ctx", "bare"])
    ap.add_argument("--bare-sets", nargs="*", default=["test"], help="sets on which to run the bare variant")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--no-latency", action="store_true")
    ap.add_argument("--no-accuracy", action="store_true")
    ap.add_argument("--server-args", default="", help="extra llama-server args, e.g. '-cms 0'")
    ap.add_argument("--tag", default="", help="suffix for results dir (e.g. for alternate server args)")
    args = ap.parse_args(argv)

    cfg = json.loads(args.config.read_text())
    models = [m for m in cfg["models"] if not args.models or m["name"] in args.models]
    cases = {s: load_cases(ROOT / f"data/cases/{s}.jsonl", args.limit) for s in args.sets}
    for m in models:
        name = m["name"] + (f"+{args.tag}" if args.tag else "")
        out_dir = ROOT / "results" / name
        out_dir.mkdir(parents=True, exist_ok=True)
        path = ROOT / "models" / m["file"]
        summary = {"model": m["name"], "file": m["file"], "quant": m["quant"],
                   "server_args": args.server_args, "started": time.strftime("%Y-%m-%dT%H:%M:%S")}
        if not path.exists():
            summary["missing"] = True
            (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
            print(f"[skip] {name}: model file missing")
            continue
        summary["file_mb"] = path.stat().st_size / 2**20
        extra = args.server_args.split() if args.server_args else []
        with Server(path, cfg["server"], extra, log=out_dir / "server.log") as srv:
            summary["rss_idle_mb"] = srv.rss_mb()
            if not args.no_accuracy:
                summary["accuracy"] = {}
                for s, cs in cases.items():
                    for v in args.variants:
                        if v == "bare" and s not in args.bare_sets:
                            continue
                        t0 = time.time()
                        rows = run_accuracy(srv, cs, v, cfg["decode"], out_dir / f"cases_{s}_{v}.jsonl")
                        summary["accuracy"][f"{s}/{v}"] = summarize_accuracy(rows, cfg["threshold"], cfg["cases"]["seed"])
                        a = summary["accuracy"][f"{s}/{v}"]["groups"]["all"]
                        print(f"[{name}] {s}/{v}: n={a['n']} saved={a['saved_mean']:.2f} "
                              f"hit2={a['hit2_rate']:.3f} full={a['full_rate']:.3f} ({time.time()-t0:.0f}s)", flush=True)
            if not args.no_latency and "test" in cases:
                summary["latency"] = run_latency(srv, cases["test"], cfg["decode"], cfg["latency"], cfg["cases"]["seed"])
                lat = summary["latency"]
                print(f"[{name}] latency p50 cold={lat['cold']['wall']['p50']:.1f} warm={lat['warm']['wall']['p50']:.1f} "
                      f"backspace={lat['backspace']['wall']['p50']:.1f} ms", flush=True)
            summary["rss_after_mb"] = srv.rss_mb()
        summary["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
