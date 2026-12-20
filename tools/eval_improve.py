#!/usr/bin/env python3
"""Integrated v2 continuation evaluation, ablation ladder, word-boundary & latency harness.

Integrates:
  - retriever.PersonalMemory (strictly causal L1 cross-session retrieval + L2 n-gram / prefix memory)
  - decoder.CompletionDecoder (token healing, phrase beam search, extension bar, calibrated scores)
  - eval_metrics (UX Tab-accept metrics, fine-grained 0.00..0.98 sweeps, dev->test dual operating points)

Writes per-case results (private, gitignored) to results/v2_<model>/ and optionally generates
docs/eval/2026-12-19-improved.{md,json} (aggregates only, verified by leak_check).
"""
from __future__ import annotations

import argparse
import importlib
import json
import random
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import eval_metrics as em  # noqa: E402
import eval_report as erp  # noqa: E402
import eval_run as er  # noqa: E402
import eval_token_boundary as etb  # noqa: E402

try:
    import retriever as _retriever_mod  # type: ignore
except ImportError:
    _retriever_mod = None

try:
    import decoder as _decoder_mod  # type: ignore
except ImportError:
    _decoder_mod = None

ROOT = TOOLS_DIR.parent

VARIANT_SPECS: dict[str, dict] = {
    "A0_baseline": {
        "splits": ("dev", "test"),
        "use_l1": False,
        "use_l2": False,
        "heal_tokens": False,
        "greedy_only": True,
    },
    "A1_heal": {
        "splits": ("dev", "test"),
        "use_l1": False,
        "use_l2": False,
        "heal_tokens": True,
        "greedy_only": True,
    },
    "A2_heal_l1": {
        "splits": ("dev", "test"),
        "use_l1": True,
        "use_l2": False,
        "heal_tokens": True,
        "greedy_only": True,
    },
    "A3_full_v2": {
        "splits": ("dev", "test"),
        "use_l1": True,
        "use_l2": True,
        "heal_tokens": True,
        "greedy_only": False,
    },
    "W0_baseline": {
        "splits": ("dev_word", "test_word"),
        "use_l1": False,
        "use_l2": False,
        "heal_tokens": False,
        "greedy_only": True,
    },
    "W3_full_v2": {
        "splits": ("dev_word", "test_word"),
        "use_l1": True,
        "use_l2": True,
        "heal_tokens": True,
        "greedy_only": False,
    },
}

DEFAULT_VARIANTS = (
    "A0_baseline",
    "A1_heal",
    "A2_heal_l1",
    "A3_full_v2",
    "W0_baseline",
    "W3_full_v2",
)


def get_retriever_module():
    global _retriever_mod
    if _retriever_mod is None:
        _retriever_mod = importlib.import_module("retriever")
    return _retriever_mod


def get_decoder_module():
    global _decoder_mod
    if _decoder_mod is None:
        _decoder_mod = importlib.import_module("decoder")
    return _decoder_mod


def get_personal_memory_cls():
    return get_retriever_module().PersonalMemory


def get_completion_decoder_cls():
    return get_decoder_module().CompletionDecoder


class ManagedServer(er.Server):
    """Server wrapper ensuring log file handles are always closed cleanly."""

    def __init__(self, model_path: Path, cfg: dict, extra_args: list[str] | None = None, log: Path | None = None):
        super().__init__(model_path, cfg, extra_args=extra_args, log=log)
        self._log_fp = None

    def __enter__(self):
        cmd = [
            "llama-server", "-m", str(self.model_path), "--port", str(self.port),
            "-c", str(self.cfg["ctx_size"]), "-ngl", str(self.cfg["n_gpu_layers"]),
            "-np", "1", "--seed", str(self.cfg["seed"]), "--no-webui", *self.extra,
        ]
        self._log_fp = open(self.log, "w") if self.log else None
        out = self._log_fp if self._log_fp is not None else subprocess.DEVNULL
        self.proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT)
        deadline = time.time() + 120
        while time.time() < deadline:
            if self.proc.poll() is not None:
                code = self.proc.returncode
                self.__exit__(None, None, None)
                raise RuntimeError(f"llama-server exited early (code {code}), see {self.log}")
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
        try:
            super().__exit__(*exc)
        finally:
            if self._log_fp is not None:
                self._log_fp.close()
                self._log_fp = None


def load_jsonl(path: Path, limit: int = 0) -> list[dict]:
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return rows[:limit] if limit else rows


def call_build_l1_prompt(memory, case: dict, examples: list[str], retriever_mod=None) -> str:
    """Invoke PersonalMemory.build_l1_prompt whether staticmethod, bound method, or module fn."""
    if memory is not None and hasattr(memory, "build_l1_prompt"):
        return memory.build_l1_prompt(case, examples)
    mod = retriever_mod or _retriever_mod
    if mod is not None and hasattr(mod, "build_l1_prompt"):
        return mod.build_l1_prompt(case, examples)
    if not examples:
        return er.build_prompt(case, "ctx")
    lines = [f"以下是我在{case['app']}里发过的相关历史原话："]
    lines += [f"我：{ex}" for ex in examples]
    lines.append("以下是当前对话我刚发的消息：")
    lines += [f"我：{h}" for h in case["history"]]
    lines.append(f"我：{case['in_msg']}{case['prefix']}")
    return "\n".join(lines)


def make_decoder_cfg(
    base_decode_cfg: dict,
    v2_cfg: dict,
    variant: str,
    overrides: dict | None = None,
) -> dict:
    spec = VARIANT_SPECS[variant]
    v2_dec = v2_cfg.get("decoder", {})
    if spec["greedy_only"]:
        cfg = {
            "heal_tokens": bool(spec["heal_tokens"]),
            "beam_width": 1,
            "n_predict": int(v2_dec.get("n_predict", base_decode_cfg.get("n_predict", 16))),
            "stop": list(v2_dec.get("stop", base_decode_cfg.get("stop", ["\n"]))),
            "early_exit_prob": 0.0,
            "ext_bar": 0.0,
            "ngram_weight": 0.0,
        }
    else:
        cfg = {
            "heal_tokens": bool(v2_dec.get("heal_tokens", True)),
            "beam_width": int(v2_dec.get("beam_width", 3)),
            "n_predict": int(v2_dec.get("n_predict", base_decode_cfg.get("n_predict", 16))),
            "stop": list(v2_dec.get("stop", base_decode_cfg.get("stop", ["\n"]))),
            "early_exit_prob": float(v2_dec.get("early_exit_prob", 0.03)),
            "ext_bar": float(v2_dec.get("ext_bar", 0.0)),
            "ngram_weight": float(v2_dec.get("ngram_weight", 0.25)),
        }
    if overrides:
        for k, v in overrides.items():
            if v is not None:
                cfg[k] = v
    return cfg


def evaluate_case(
    case: dict,
    variant: str,
    decoder,
    memory=None,
    l1_top_k: int = 4,
    cache_prompt: bool = True,
) -> dict:
    """Run one case through the requested ablation variant and compute metrics."""
    spec = VARIANT_SPECS[variant]
    if spec["use_l1"] and memory is not None:
        t0 = time.perf_counter()
        examples = memory.retrieve(case, top_k=l1_top_k)
        prompt = call_build_l1_prompt(memory, case, examples)
        retrieve_ms = (time.perf_counter() - t0) * 1000.0
    else:
        examples = []
        prompt = er.build_prompt(case, "ctx")
        retrieve_ms = 0.0

    if spec["use_l2"] and memory is not None:
        t1 = time.perf_counter()
        extra_candidates = memory.prefix_memory_candidates(case)
        rerank_bonus_fn = lambda cand, _c=case: memory.ngram_bonus(_c, cand)  # noqa: E731
        l2_prep_ms = (time.perf_counter() - t1) * 1000.0
    else:
        extra_candidates = None
        rerank_bonus_fn = None
        l2_prep_ms = 0.0

    res = decoder.predict(
        prompt,
        case["prefix"],
        rerank_bonus_fn=rerank_bonus_fn,
        extra_candidates=extra_candidates,
        cache_prompt=cache_prompt,
    )
    pred = em.truncate_prediction(res["pred"])
    metrics = em.case_metrics(pred, case["target"])
    decode_ms = float(res.get("wall_ms", 0.0))
    return {
        "id": case["id"],
        "source": case["source"],
        "kind": case["kind"],
        "k": case["k"],
        "raw": res.get("raw", pred),
        "pred": pred,
        "target": case["target"],
        "lps": res.get("lps", []),
        "healed_chars": int(res.get("healed_chars", 0)),
        "n_candidates": int(res.get("n_candidates", 1)),
        "l1_n_examples": len(examples),
        "l2_n_extra": len(extra_candidates) if extra_candidates else 0,
        "scores": dict(res["scores"]),
        "retrieve_ms": retrieve_ms,
        "l2_prep_ms": l2_prep_ms,
        "decode_ms": decode_ms,
        "wall_ms": retrieve_ms + l2_prep_ms + decode_ms,
        **metrics,
    }


def run_variant_split(
    cases: list[dict],
    variant: str,
    decoder,
    memory=None,
    l1_top_k: int = 4,
    out_path: Path | None = None,
) -> list[dict]:
    rows: list[dict] = []
    fp = open(out_path, "w") if out_path else None
    try:
        for c in cases:
            row = evaluate_case(c, variant, decoder, memory=memory, l1_top_k=l1_top_k)
            rows.append(row)
            if fp is not None:
                fp.write(json.dumps(row, ensure_ascii=False) + "\n")
    finally:
        if fp is not None:
            fp.close()
    return rows


def upgrade_baseline_rows(rows: list[dict], out_path: Path | None = None) -> list[dict]:
    """Enrich v1 baseline JSONL rows with v2 Tab-Accept UX fields without altering predictions."""
    upgraded: list[dict] = []
    fp = open(out_path, "w") if out_path else None
    try:
        for r in rows:
            pred = em.truncate_prediction(r["pred"])
            m = em.case_metrics(pred, r["target"])
            wall = float(r.get("wall_ms", 0.0))
            scores = dict(r["scores"])
            row = {
                "id": r["id"],
                "source": r["source"],
                "kind": r["kind"],
                "k": r["k"],
                "raw": r.get("raw", pred),
                "pred": pred,
                "target": r["target"],
                "lps": r.get("lps", []),
                "healed_chars": 0,
                "n_candidates": 1,
                "l1_n_examples": 0,
                "l2_n_extra": 0,
                "scores": scores,
                "retrieve_ms": 0.0,
                "l2_prep_ms": 0.0,
                "decode_ms": wall,
                "wall_ms": wall,
                **m,
            }
            upgraded.append(row)
            if fp is not None:
                fp.write(json.dumps(row, ensure_ascii=False) + "\n")
    finally:
        if fp is not None:
            fp.close()
    return upgraded


def kind_group_key(r: dict) -> str:
    kind = str(r["kind"])
    k = r.get("k")
    if kind.endswith("-w") or kind.endswith("-k"):
        return f"{kind}{k}"
    if "-w" in kind or "-k" in kind:
        return kind
    if isinstance(k, str) and (k.startswith("w") or k.startswith("k")):
        return f"{kind}-{k}"
    return f"{kind}-k{k}"


def compute_alignment_map(port: int, cases: list[dict]) -> dict[str, bool]:
    """Return {case_id: True if prefix cut lands on a model BPE token boundary}."""
    out: dict[str, bool] = {}
    for c in cases:
        toks = etb.tokenize(port, c["prefix"] + c["target"])
        out[c["id"]] = len(c["prefix"].encode("utf-8")) in etb.boundaries(toks)
    return out


def summarize_v2_accuracy(
    rows: list[dict],
    thr_cfg: dict,
    seed: int,
    aligned_map: dict[str, bool] | None = None,
) -> dict:
    groups: dict[str, list[dict]] = {"all": rows}
    for v in sorted({r["source"] for r in rows}):
        groups[f"source={v}"] = [r for r in rows if r["source"] == v]
    for gk in sorted({kind_group_key(r) for r in rows}):
        groups[gk] = [r for r in rows if kind_group_key(r) == gk]
    if aligned_map is not None:
        al = [r for r in rows if aligned_map.get(r["id"], True)]
        mis = [r for r in rows if not aligned_map.get(r["id"], True)]
        groups["token_aligned"] = al
        groups["token_misaligned"] = mis

    out: dict = {"groups": {g: em.aggregate(rs) for g, rs in groups.items()}}
    out["ci95"] = {
        "saved_mean": em.bootstrap_ci([r["saved"] for r in rows], seed=seed),
        "hit2_rate": em.bootstrap_ci([float(r["hit2"]) for r in rows], seed=seed),
        "exact_prefix_rate": em.bootstrap_ci(
            [float(r.get("exact_prefix", False)) for r in rows if r.get("pred_len", len(r.get("pred", ""))) >= 1],
            seed=seed,
        ),
    }

    thresholds = em.fine_thresholds(
        start=float(thr_cfg.get("start", 0.0)),
        stop=float(thr_cfg.get("stop", 0.98)),
        step=float(thr_cfg.get("step", 0.02)),
    )
    score_keys = [k for k in em.DEFAULT_SCORES if rows and k in rows[0].get("scores", {})]
    out["auc"] = {k: em.auc(rows, k) for k in score_keys}
    out["sweeps"] = {k: em.threshold_sweep(rows, k, thresholds) for k in score_keys}

    n = len(rows)
    healed = [r for r in rows if r.get("healed_chars", 0) > 0]
    out["diagnostics"] = {
        "healed_rate": len(healed) / n if n else 0.0,
        "healed_chars_mean_when_healed": (sum(r["healed_chars"] for r in healed) / len(healed)) if healed else 0.0,
        "n_candidates_mean": (sum(r.get("n_candidates", 1) for r in rows) / n) if n else 0.0,
        "l1_hit_rate": (sum(1 for r in rows if r.get("l1_n_examples", 0) > 0) / n) if n else 0.0,
        "l1_examples_mean": (sum(r.get("l1_n_examples", 0) for r in rows) / n) if n else 0.0,
        "l2_extra_rate": (sum(1 for r in rows if r.get("l2_n_extra", 0) > 0) / n) if n else 0.0,
    }
    out["latency_ms"] = {
        "p50": em.percentile([r["wall_ms"] for r in rows], 0.5),
        "p95": em.percentile([r["wall_ms"] for r in rows], 0.95),
        "retrieve_p50": em.percentile([r.get("retrieve_ms", 0.0) for r in rows], 0.5),
        "decode_p50": em.percentile([r.get("decode_ms", r["wall_ms"]) for r in rows], 0.5),
    }
    return out


def run_v2_latency(
    server,
    decoder,
    memory,
    cases: list[dict],
    decode_cfg: dict,
    v2_cfg: dict,
    lat_cfg: dict,
    seed: int,
) -> dict:
    """Measure end-to-end wall latency (retrieval + token healing + beam decode) for cold, warm, backspace."""
    rnd = random.Random(seed)
    sample = rnd.sample(cases, min(lat_cfg["sample_size"], len(cases)))
    l1_top_k = int(v2_cfg.get("l1_top_k", 4))
    stop = list(v2_cfg.get("decoder", {}).get("stop", decode_cfg.get("stop", ["\n"])))
    n_pred = int(decode_cfg["latency_n_predict"])

    # Warmup
    for c in sample[: lat_cfg["warmup"]]:
        exs = memory.retrieve(c, top_k=l1_top_k) if memory is not None else []
        p = call_build_l1_prompt(memory, c, exs)
        extra = memory.prefix_memory_candidates(c) if memory is not None else None
        bonus_fn = (lambda cand, _c=c: memory.ngram_bonus(_c, cand)) if memory is not None else None
        decoder.predict(p, c["prefix"], rerank_bonus_fn=bonus_fn, extra_candidates=extra, cache_prompt=False)

    l1_ret_times: list[float] = []
    buckets = {
        k: {"wall": [], "l2_prep_ms": [], "decode_ms": []}
        for k in ("cold", "warm", "backspace")
    }
    warm_plus_l1: list[float] = []

    for i, c in enumerate(sample):
        # 1. Cold: full L1 retrieval + L2 prep + uncached decode
        t0 = time.perf_counter()
        t_r0 = time.perf_counter()
        exs = memory.retrieve(c, top_k=l1_top_k) if memory is not None else []
        full_prompt = call_build_l1_prompt(memory, c, exs)
        ret_ms = (time.perf_counter() - t_r0) * 1000.0
        l1_ret_times.append(ret_ms)

        t_l0 = time.perf_counter()
        extra = memory.prefix_memory_candidates(c) if memory is not None else None
        bonus_fn = (lambda cand, _c=c: memory.ngram_bonus(_c, cand)) if memory is not None else None
        l2_ms = (time.perf_counter() - t_l0) * 1000.0

        t_d0 = time.perf_counter()
        decoder.predict(
            full_prompt,
            c["prefix"],
            rerank_bonus_fn=bonus_fn,
            extra_candidates=extra,
            cache_prompt=False,
        )
        dec_ms = (time.perf_counter() - t_d0) * 1000.0
        cold_wall = (time.perf_counter() - t0) * 1000.0
        buckets["cold"]["wall"].append(cold_wall)
        buckets["cold"]["l2_prep_ms"].append(l2_ms)
        buckets["cold"]["decode_ms"].append(dec_ms)

        # 2. Warm: prime context prefix (L1 + session history + in_msg), then user commits prefix
        ctx_prefix = full_prompt[: len(full_prompt) - len(c["prefix"])]
        server.complete(ctx_prefix, 1, stop, cache_prompt=True)

        t_w0 = time.perf_counter()
        t_wl0 = time.perf_counter()
        extra_w = memory.prefix_memory_candidates(c) if memory is not None else None
        bonus_w = (lambda cand, _c=c: memory.ngram_bonus(_c, cand)) if memory is not None else None
        l2_w_ms = (time.perf_counter() - t_wl0) * 1000.0

        t_wd0 = time.perf_counter()
        decoder.predict(
            full_prompt,
            c["prefix"],
            rerank_bonus_fn=bonus_w,
            extra_candidates=extra_w,
            cache_prompt=True,
        )
        dec_w_ms = (time.perf_counter() - t_wd0) * 1000.0
        warm_wall = (time.perf_counter() - t_w0) * 1000.0
        buckets["warm"]["wall"].append(warm_wall)
        buckets["warm"]["l2_prep_ms"].append(l2_w_ms)
        buckets["warm"]["decode_ms"].append(dec_w_ms)
        warm_plus_l1.append(warm_wall + ret_ms)

        # 3. Backspace: user deletes 1-2 chars from prefix (keeping >=1 char in prefix when len>=2)
        cut = min(1 + (i % 2), max(1, len(c["prefix"]) - 1)) if len(c["prefix"]) >= 2 else 1
        prefix_back = c["prefix"][:-cut]
        prompt_back = ctx_prefix + prefix_back
        c_back = {**c, "prefix": prefix_back}

        t_b0 = time.perf_counter()
        t_bl0 = time.perf_counter()
        extra_b = (memory.prefix_memory_candidates(c_back) if (memory is not None and prefix_back) else None)
        bonus_b = (lambda cand, _cb=c_back: memory.ngram_bonus(_cb, cand)) if (memory is not None and prefix_back) else None
        l2_b_ms = (time.perf_counter() - t_bl0) * 1000.0

        t_bd0 = time.perf_counter()
        decoder.predict(
            prompt_back,
            prefix_back,
            rerank_bonus_fn=bonus_b,
            extra_candidates=extra_b,
            cache_prompt=True,
        )
        dec_b_ms = (time.perf_counter() - t_bd0) * 1000.0
        back_wall = (time.perf_counter() - t_b0) * 1000.0
        buckets["backspace"]["wall"].append(back_wall)
        buckets["backspace"]["l2_prep_ms"].append(l2_b_ms)
        buckets["backspace"]["decode_ms"].append(dec_b_ms)

    def stats(xs: list[float]) -> dict:
        return {"p50": em.percentile(xs, 0.5), "p95": em.percentile(xs, 0.95)}

    out: dict = {
        "n": len(sample),
        "n_predict": n_pred,
        "l1_retrieve_ms": stats(l1_ret_times),
        "warm_plus_l1_wall": stats(warm_plus_l1),
    }
    for k, d in buckets.items():
        out[k] = {
            "wall": stats(d["wall"]),
            "l2_prep_ms": stats(d["l2_prep_ms"]),
            "decode_ms": stats(d["decode_ms"]),
        }
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", type=Path, default=ROOT / "eval/config.json")
    ap.add_argument("--models", nargs="*", help="models to run (default: config v2.primary_models)")
    ap.add_argument("--variants", nargs="*", default=list(DEFAULT_VARIANTS))
    ap.add_argument("--sets", nargs="*", help="restrict splits (e.g. 'dev' during dev-only tuning)")
    ap.add_argument("--limit", type=int, default=0, help="cap cases per split (0 = full)")
    ap.add_argument("--port", type=int, default=0, help="override llama-server port")
    ap.add_argument("--beam-width", type=int, default=None)
    ap.add_argument("--ext-bar", type=float, default=None)
    ap.add_argument("--ngram-weight", type=float, default=None)
    ap.add_argument("--early-exit-prob", type=float, default=None)
    ap.add_argument("--no-reuse-a0", action="store_true", help="re-run A0_baseline live instead of reusing results/<model>/")
    ap.add_argument("--no-latency", action="store_true")
    ap.add_argument("--no-accuracy", action="store_true")
    ap.add_argument("--no-token-boundary", action="store_true")
    ap.add_argument("--fresh", action="store_true", help="overwrite existing results/v2_<model>/summary.json instead of merging")
    ap.add_argument("--tag", default="", help="optional suffix on results/v2_<tag>_<model>")
    ap.add_argument("--report", action="store_true", help="generate docs/eval/2026-12-19-improved.{md,json} after run")
    ap.add_argument("--report-only", action="store_true", help="only build public report from existing results/v2_*/")
    ap.add_argument("--report-stem", default="2026-12-19-improved")
    args = ap.parse_args(argv)

    if args.report_only:
        md_path, js_path = erp.write_v2_report(stem=args.report_stem, root=ROOT)
        print(f"wrote {md_path} and {js_path} (leak check passed)")
        return 0

    cfg = json.loads(args.config.read_text())
    v2_cfg = dict(cfg.get("v2", {}))
    v2_dec_cfg = dict(v2_cfg.get("decoder", {}))
    overrides = {
        "beam_width": args.beam_width,
        "ext_bar": args.ext_bar,
        "ngram_weight": args.ngram_weight,
        "early_exit_prob": args.early_exit_prob,
    }
    for k, v in overrides.items():
        if v is not None:
            v2_dec_cfg[k] = v
    v2_cfg["decoder"] = v2_dec_cfg

    srv_cfg = dict(cfg["server"])
    if args.port:
        srv_cfg["port"] = args.port

    target_names = args.models or v2_cfg.get("primary_models") or ["Qwen3-0.6B-Base", "Qwen3-1.7B-Base"]
    models = [m for m in cfg["models"] if m["name"] in target_names]

    # Determine needed splits across requested variants
    needed_splits: list[str] = []
    for v in args.variants:
        if v not in VARIANT_SPECS:
            raise ValueError(f"unknown variant {v}; valid: {list(VARIANT_SPECS)}")
        for sp in VARIANT_SPECS[v]["splits"]:
            if args.sets and sp not in args.sets:
                continue
            if sp not in needed_splits:
                needed_splits.append(sp)
    if not args.no_latency and "test" not in needed_splits and (not args.sets or "test" in args.sets):
        needed_splits.append("test")

    cases_by_split: dict[str, list[dict]] = {}
    for sp in needed_splits:
        p = ROOT / f"data/cases/{sp}.jsonl"
        if p.exists():
            cases_by_split[sp] = load_jsonl(p, args.limit)
        else:
            print(f"[warn] split file {p} not found; skipping {sp}", flush=True)

    corpus = load_jsonl(ROOT / "data/corpus.jsonl")
    PersonalMemory = get_personal_memory_cls()
    CompletionDecoder = get_completion_decoder_cls()
    memory = PersonalMemory(corpus)

    thr_cfg = v2_cfg.get("threshold", {})
    seed = int(cfg["cases"]["seed"])
    l1_top_k = int(v2_cfg.get("l1_top_k", 4))

    for m in models:
        dir_name = f"v2_{args.tag}_{m['name']}" if args.tag else f"v2_{m['name']}"
        out_dir = ROOT / "results" / dir_name
        out_dir.mkdir(parents=True, exist_ok=True)
        model_path = ROOT / "models" / m["file"]
        summary_path = out_dir / "summary.json"

        if summary_path.exists() and not args.fresh:
            summary = json.loads(summary_path.read_text())
        else:
            summary = {"accuracy": {}, "gates": {}}

        summary.update({
            "model": m["name"],
            "file": m["file"],
            "quant": m["quant"],
            "v2_config": v2_cfg,
            "started": summary.get("started") or time.strftime("%Y-%m-%dT%H:%M:%S"),
        })
        if not model_path.exists():
            summary["missing"] = True
            summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2))
            print(f"[skip] {dir_name}: model file missing", flush=True)
            continue

        summary["file_mb"] = model_path.stat().st_size / 2**20
        summary.setdefault("accuracy", {})
        summary.setdefault("gates", {})

        with ManagedServer(model_path, srv_cfg, log=out_dir / "server.log") as srv:
            summary["rss_idle_mb"] = srv.rss_mb()

            aligned_maps: dict[str, dict[str, bool]] = {}
            if not args.no_token_boundary and not args.no_accuracy:
                for sp, cs in cases_by_split.items():
                    aligned_maps[sp] = compute_alignment_map(srv.port, cs)

            if not args.no_accuracy:
                for v in args.variants:
                    spec = VARIANT_SPECS[v]
                    v_splits = [sp for sp in spec["splits"] if sp in cases_by_split and (not args.sets or sp in args.sets)]
                    if not v_splits:
                        continue
                    dec_cfg = make_decoder_cfg(cfg["decode"], v2_cfg, v)
                    dec = CompletionDecoder(srv, dec_cfg, model_path=model_path)

                    for sp in v_splits:
                        cs = cases_by_split[sp]
                        out_jsonl = out_dir / f"cases_{sp}_{v}.jsonl"
                        t0 = time.time()
                        v1_jsonl = ROOT / "results" / m["name"] / f"cases_{sp}_ctx.jsonl"
                        if v == "A0_baseline" and not args.no_reuse_a0 and args.limit == 0 and v1_jsonl.exists():
                            raw_rows = load_jsonl(v1_jsonl)
                            rows = upgrade_baseline_rows(raw_rows, out_path=out_jsonl)
                            mode_tag = "reused"
                        else:
                            rows = run_variant_split(
                                cs, v, dec, memory=memory, l1_top_k=l1_top_k, out_path=out_jsonl
                            )
                            mode_tag = "live"

                        acc_sum = summarize_v2_accuracy(
                            rows, thr_cfg, seed=seed, aligned_map=aligned_maps.get(sp)
                        )
                        summary["accuracy"][f"{sp}/{v}"] = acc_sum
                        a = acc_sum["groups"]["all"]
                        print(
                            f"[{dir_name}] {sp}/{v} ({mode_tag}): n={a['n']} "
                            f"saved={a['saved_mean']:.3f} hit2={a['hit2_rate']:.3f} "
                            f"exact={a['exact_prefix_rate']:.3f} ({time.time() - t0:.1f}s)",
                            flush=True,
                        )

                    dev_sp, test_sp = spec["splits"]
                    dev_key, test_key = f"{dev_sp}/{v}", f"{test_sp}/{v}"
                    if dev_key in summary["accuracy"] and test_key in summary["accuracy"]:
                        gate_scores = (
                            ("p_first", "gm2", "gm_all")
                            if v in ("A0_baseline", "W0_baseline")
                            else em.DEFAULT_SCORES
                        )
                        gates = em.select_operating_points(
                            summary["accuracy"][dev_key],
                            summary["accuracy"][test_key],
                            max_wrong_show_rate=float(thr_cfg.get("max_wrong_show_rate", 0.25)),
                            min_precision=float(thr_cfg.get("usability_min_precision", 0.50)),
                            min_show_bar=float(thr_cfg.get("usability_min_show_rate", 0.15)),
                            fallback_min_show=float(thr_cfg.get("fallback_min_show_rate", 0.05)),
                            score_keys=gate_scores,
                        )
                        summary["gates"][v] = gates
                        ug = gates.get("usability_gate", {})
                        ut = ug.get("test") or {}
                        print(
                            f"[{dir_name}] {v} usability_gate ({ug.get('score')}@{ug.get('threshold')}): "
                            f"test show={ut.get('show_rate', 0.0):.3f} prec={ut.get('precision', 0.0):.3f} "
                            f"exact={ut.get('exact_prefix_rate', 0.0):.3f} pass={ug.get('meets_bar_test')}",
                            flush=True,
                        )
                    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2))

            if not args.no_latency and "test" in cases_by_split:
                lat_dec_cfg = make_decoder_cfg(
                    cfg["decode"],
                    v2_cfg,
                    "A3_full_v2",
                    overrides={"n_predict": int(cfg["decode"]["latency_n_predict"])},
                )
                lat_dec = CompletionDecoder(srv, lat_dec_cfg, model_path=model_path)
                t0 = time.time()
                summary["latency_v2"] = run_v2_latency(
                    srv,
                    lat_dec,
                    memory,
                    cases_by_split["test"],
                    cfg["decode"],
                    v2_cfg,
                    cfg["latency"],
                    seed=seed,
                )
                lat = summary["latency_v2"]
                print(
                    f"[{dir_name}] latency_v2 p50: cold={lat['cold']['wall']['p50']:.1f} "
                    f"warm={lat['warm']['wall']['p50']:.1f} backspace={lat['backspace']['wall']['p50']:.1f} "
                    f"l1_ret={lat['l1_retrieve_ms']['p50']:.2f} ms ({time.time() - t0:.1f}s)",
                    flush=True,
                )

            summary["rss_after_mb"] = srv.rss_mb()

        summary["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2))

    if args.report:
        md_path, js_path = erp.write_v2_report(stem=args.report_stem, root=ROOT)
        print(f"wrote {md_path} and {js_path} (leak check passed)", flush=True)

    return 0


if __name__ == "__main__":
    sys.exit(main())
