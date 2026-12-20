"""Pure metric functions for continuation evaluation (no I/O, unit-tested)."""
from __future__ import annotations

import math
import random
import re
from collections import defaultdict

SENT_END_RE = re.compile(r"[。！？!?；;\n]")
DEFAULT_SCORES = ("p_first", "gm2", "gm_all", "combined")


def truncate_prediction(text: str) -> str:
    """Cut a raw continuation at the first sentence terminator; strip a leading space only."""
    m = SENT_END_RE.search(text)
    return text[: m.start()] if m else text


def lcp(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def case_metrics(pred: str, target: str) -> dict:
    saved = lcp(pred, target)
    need = min(2, len(target))
    plen = len(pred)
    return {
        "saved": saved,
        "hit2": saved >= need,
        "full": saved == len(target),
        "target_len": len(target),
        "pred_len": plen,
        "exact_prefix": plen >= 1 and saved == plen,
        "wrong_tail": plen - saved,
    }


def scores_from_logprobs(lps: list[float]) -> dict:
    """Confidence scores in [0, 1] derived from per-token log-probabilities."""
    if not lps:
        return {"p_first": 0.0, "gm2": 0.0, "gm_all": 0.0}
    return {
        "p_first": math.exp(lps[0]),
        "gm2": math.exp(sum(lps[:2]) / len(lps[:2])),
        "gm_all": math.exp(sum(lps) / len(lps)),
    }


def bucket(saved: int) -> str:
    if saved <= 2:
        return str(saved)
    if saved <= 5:
        return "3-5"
    if saved <= 10:
        return "6-10"
    return "11+"


def _pred_len(r: dict) -> int | None:
    if "pred_len" in r and r["pred_len"] is not None:
        return int(r["pred_len"])
    if "pred" in r and r["pred"] is not None:
        return len(r["pred"])
    return None


def aggregate(rows: list[dict]) -> dict:
    """rows: dicts with saved, hit2, full, target_len (and optional pred / pred_len)."""
    n = len(rows)
    if n == 0:
        return {"n": 0}
    dist = defaultdict(int)
    for r in rows:
        dist[bucket(r["saved"])] += 1
    total_target = sum(r["target_len"] for r in rows)
    ne = [r for r in rows if (_pred_len(r) or 0) >= 1]
    exact_hits = sum(1 for r in ne if r["saved"] == _pred_len(r))
    wrong_tail_sum = sum((_pred_len(r) - r["saved"]) for r in ne)
    return {
        "n": n,
        "saved_mean": sum(r["saved"] for r in rows) / n,
        "saved_ratio": sum(r["saved"] for r in rows) / total_target if total_target else 0.0,
        "hit2_rate": sum(r["hit2"] for r in rows) / n,
        "full_rate": sum(r["full"] for r in rows) / n,
        "exact_prefix_rate": exact_hits / len(ne) if ne else 0.0,
        "wrong_tail_mean": wrong_tail_sum / len(ne) if ne else 0.0,
        "saved_dist": {k: dist[k] / n for k in ["0", "1", "2", "3-5", "6-10", "11+"]},
    }


def bootstrap_ci(values: list[float], iters: int = 1000, seed: int = 0, alpha: float = 0.05):
    if not values:
        return (0.0, 0.0)
    rnd = random.Random(seed)
    n = len(values)
    means = sorted(sum(values[rnd.randrange(n)] for _ in range(n)) / n for _ in range(iters))
    return (means[int(alpha / 2 * iters)], means[int((1 - alpha / 2) * iters) - 1])


def fine_thresholds(start: float = 0.0, stop: float = 0.98, step: float = 0.02) -> list[float]:
    """Generate threshold grid (default 0.00 to 0.98 step 0.02)."""
    n = int(round((stop - start) / step)) + 1
    return [round(start + i * step, 4) for i in range(n)]


def threshold_sweep(rows: list[dict], score_key: str, thresholds: list[float]) -> list[dict]:
    """rows need: saved, hit2, and scores[score_key]. Rates are over all cases.

    When pred or pred_len is present on a row, empty predictions (len == 0) cannot
    be displayed as ghost text and are never counted as shown.
    Computes Tab-Accept UX metrics among shown suggestions with len(pred) >= 1:
      - exact_prefix_rate: fraction where saved == len(pred) (zero wrong chars on Tab)
      - wrong_tail_mean: average wrong trailing characters (len(pred) - saved)
    """
    n = len(rows)
    out = []
    for t in thresholds:
        shown = [
            r for r in rows
            if (_pred_len(r) is None or _pred_len(r) >= 1) and r["scores"][score_key] >= t
        ]
        hits = sum(r["hit2"] for r in shown)
        ne = [r for r in shown if (_pred_len(r) or 0) >= 1]
        exact_hits = sum(1 for r in ne if r["saved"] == _pred_len(r))
        wrong_tail_sum = sum((_pred_len(r) - r["saved"]) for r in ne)
        out.append({
            "threshold": round(t, 4),
            "show_rate": len(shown) / n if n else 0.0,
            "precision": hits / len(shown) if shown else 0.0,
            "wrong_show_rate": (len(shown) - hits) / n if n else 0.0,
            "saved_mean": sum(r["saved"] for r in shown) / n if n else 0.0,
            "exact_prefix_rate": exact_hits / len(ne) if ne else 0.0,
            "wrong_tail_mean": wrong_tail_sum / len(ne) if ne else 0.0,
        })
    return out


def pick_threshold(sweep: list[dict], max_wrong_show_rate: float) -> dict | None:
    ok = [s for s in sweep if s["wrong_show_rate"] <= max_wrong_show_rate]
    if not ok:
        return None
    return max(ok, key=lambda s: (s["saved_mean"], -s["threshold"]))


def pick_usability_threshold(
    sweep: list[dict],
    min_precision: float = 0.50,
    precision_key: str = "precision",
    fallback_min_show: float = 0.05,
    min_show_guard: float = 0.005,
) -> dict | None:
    """Pick threshold on dev for the usability bar.

    Finds the threshold achieving sweep[precision_key] >= min_precision (with
    show_rate >= min_show_guard to avoid 1-case statistical flukes) that maximizes
    (show_rate, saved_mean, -threshold). If dev max precision < min_precision,
    falls back to the highest-precision threshold with show_rate >= fallback_min_show.
    """
    if not sweep:
        return None
    ok = [
        s for s in sweep
        if s["show_rate"] >= min_show_guard and s.get(precision_key, 0.0) >= min_precision
    ]
    if ok:
        best = max(ok, key=lambda s: (s["show_rate"], s["saved_mean"], -s["threshold"]))
        return {**best, "met_precision_on_dev": True, "fallback_used": False}
    fb = [s for s in sweep if s["show_rate"] >= fallback_min_show]
    if not fb:
        fb = [s for s in sweep if s["show_rate"] > 0.0]
    if not fb:
        return None
    best = max(fb, key=lambda s: (s.get(precision_key, 0.0), s["saved_mean"], -s["threshold"]))
    return {**best, "met_precision_on_dev": False, "fallback_used": True}


def find_sweep_row(sweep: list[dict], thr: float) -> dict:
    return min(sweep, key=lambda r: abs(r["threshold"] - thr))


def select_operating_points(
    dev_acc: dict,
    test_acc: dict,
    max_wrong_show_rate: float = 0.25,
    min_precision: float = 0.50,
    min_show_bar: float = 0.15,
    fallback_min_show: float = 0.05,
    min_show_guard: float = 0.005,
    score_keys: tuple[str, ...] = DEFAULT_SCORES,
) -> dict:
    """Select score & threshold strictly on dev, then evaluate frozen threshold on test.

    Returns dict with:
      - baseline_gate: maximize saved_mean on dev subject to wrong_show_rate <= max_wrong_show_rate
      - usability_gate: precision >= min_precision on dev maximizing show_rate / saved_mean
      - tab_exact_gate: exact_prefix_rate >= min_precision on dev maximizing show_rate / saved_mean
      - at_show_bar_gate: highest precision on dev subject to show_rate >= min_show_bar
    """
    dev_sweeps = dev_acc.get("sweeps", {})
    test_sweeps = test_acc.get("sweeps", {})
    dev_auc = dev_acc.get("auc", {})
    test_auc = test_acc.get("auc", {})
    keys = [k for k in score_keys if k in dev_sweeps and k in test_sweeps]
    if not keys:
        return {}

    def _auc_val(k: str) -> float:
        v = dev_auc.get(k, float("nan"))
        return v if v == v else -1.0

    # 1. Baseline-comparable gate: pick score with highest dev ROC AUC, then max saved_mean at wrong <= max_wrong
    best_auc_score = max(keys, key=_auc_val)
    b_dev = pick_threshold(dev_sweeps[best_auc_score], max_wrong_show_rate)
    if b_dev is None:
        baseline_gate = {
            "score": best_auc_score,
            "auc_dev": dev_auc.get(best_auc_score),
            "auc_test": test_auc.get(best_auc_score),
            "threshold": None,
            "chosen_on": "dev",
            "max_wrong_show_rate": max_wrong_show_rate,
            "dev": None,
            "test": None,
        }
    else:
        b_test = find_sweep_row(test_sweeps[best_auc_score], b_dev["threshold"])
        baseline_gate = {
            "score": best_auc_score,
            "auc_dev": dev_auc.get(best_auc_score),
            "auc_test": test_auc.get(best_auc_score),
            "threshold": b_dev["threshold"],
            "chosen_on": "dev",
            "max_wrong_show_rate": max_wrong_show_rate,
            "dev": b_dev,
            "test": b_test,
        }

    # 2 & 3. Usability-bar gates (hit2 precision >= 0.50 and exact_prefix_rate >= 0.50)
    def _build_usability_gate(pkey: str) -> dict:
        cands = []
        for k in keys:
            pick = pick_usability_threshold(
                dev_sweeps[k],
                min_precision=min_precision,
                precision_key=pkey,
                fallback_min_show=fallback_min_show,
                min_show_guard=min_show_guard,
            )
            if pick is not None:
                cands.append((k, pick))
        if not cands:
            return {
                "score": best_auc_score,
                "threshold": None,
                "chosen_on": "dev",
                "precision_key": pkey,
                "min_precision": min_precision,
                "min_show_rate_bar": min_show_bar,
                "met_precision_on_dev": False,
                "fallback_used": True,
                "meets_bar_dev": False,
                "meets_bar_test": False,
                "dev": None,
                "test": None,
            }
        met = [kc for kc in cands if kc[1]["met_precision_on_dev"]]
        if met:
            uk, u_pick = max(
                met,
                key=lambda kc: (
                    kc[1]["show_rate"],
                    kc[1]["saved_mean"],
                    _auc_val(kc[0]),
                    -kc[1]["threshold"],
                ),
            )
        else:
            uk, u_pick = max(
                cands,
                key=lambda kc: (
                    kc[1].get(pkey, 0.0),
                    kc[1]["saved_mean"],
                    _auc_val(kc[0]),
                    -kc[1]["threshold"],
                ),
            )
        u_dev_clean = {k: v for k, v in u_pick.items() if k not in ("met_precision_on_dev", "fallback_used")}
        u_test = find_sweep_row(test_sweeps[uk], u_dev_clean["threshold"])
        return {
            "score": uk,
            "auc_dev": dev_auc.get(uk),
            "auc_test": test_auc.get(uk),
            "threshold": u_dev_clean["threshold"],
            "chosen_on": "dev",
            "precision_key": pkey,
            "min_precision": min_precision,
            "min_show_rate_bar": min_show_bar,
            "met_precision_on_dev": u_pick["met_precision_on_dev"],
            "fallback_used": u_pick["fallback_used"],
            "meets_bar_dev": bool(
                u_dev_clean["show_rate"] >= min_show_bar and u_dev_clean.get(pkey, 0.0) >= min_precision
            ),
            "meets_bar_test": bool(
                u_test["show_rate"] >= min_show_bar and u_test.get(pkey, 0.0) >= min_precision
            ),
            "dev": u_dev_clean,
            "test": u_test,
        }

    usability_gate = _build_usability_gate("precision")
    tab_exact_gate = _build_usability_gate("exact_prefix_rate")

    # 4. Diagnostic point at show_rate >= min_show_bar (15%), selected strictly on dev
    show_cands = [
        (k, r)
        for k in keys
        for r in dev_sweeps[k]
        if r["show_rate"] >= min_show_bar
    ]
    if show_cands:
        sk, s_dev = max(
            show_cands,
            key=lambda kr: (
                kr[1]["precision"],
                kr[1]["exact_prefix_rate"],
                kr[1]["saved_mean"],
                _auc_val(kr[0]),
                -kr[1]["threshold"],
            ),
        )
        s_test = find_sweep_row(test_sweeps[sk], s_dev["threshold"])
        at_show_bar_gate = {
            "score": sk,
            "auc_dev": dev_auc.get(sk),
            "auc_test": test_auc.get(sk),
            "threshold": s_dev["threshold"],
            "chosen_on": "dev",
            "min_show_rate_bar": min_show_bar,
            "dev": s_dev,
            "test": s_test,
        }
    else:
        at_show_bar_gate = {
            "score": best_auc_score,
            "threshold": None,
            "chosen_on": "dev",
            "min_show_rate_bar": min_show_bar,
            "dev": None,
            "test": None,
        }

    return {
        "baseline_gate": baseline_gate,
        "usability_gate": usability_gate,
        "tab_exact_gate": tab_exact_gate,
        "at_show_bar_gate": at_show_bar_gate,
    }


def auc(rows: list[dict], score_key: str) -> float:
    """ROC AUC of the score for predicting hit2 (Mann-Whitney)."""
    pos = [r["scores"][score_key] for r in rows if r["hit2"]]
    neg = [r["scores"][score_key] for r in rows if not r["hit2"]]
    if not pos or not neg:
        return float("nan")
    ranked = sorted([(s, 1) for s in pos] + [(s, 0) for s in neg])
    rank_sum, i = 0.0, 0
    while i < len(ranked):
        j = i
        while j < len(ranked) and ranked[j][0] == ranked[i][0]:
            j += 1
        avg_rank = (i + 1 + j) / 2
        rank_sum += avg_rank * sum(1 for k in range(i, j) if ranked[k][1])
        i = j
    return (rank_sum - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg))


def percentile(values: list[float], q: float) -> float:
    if not values:
        return float("nan")
    s = sorted(values)
    idx = q * (len(s) - 1)
    lo, hi = math.floor(idx), math.ceil(idx)
    return s[lo] + (s[hi] - s[lo]) * (idx - lo)
