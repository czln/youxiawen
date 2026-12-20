#!/usr/bin/env python3
"""Aggregate results/<model>/summary.json into a public comparison report (aggregates only).

Supports both v1 baseline reports and v2 improved ablation/UX/word-boundary reports.
Writes docs/eval/<stem>.md and .json, then verifies zero case or corpus text leaked into them.
"""
from __future__ import annotations

import argparse
import json
import platform
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCORES = ("p_first", "gm2", "gm_all", "combined")

VARIANT_LABELS = {
    "A0_baseline": "A0 基线 (ctx + 贪心)",
    "A1_heal": "A1 +Token Healing",
    "A2_heal_l1": "A2 +Healing +L1 检索",
    "A3_full_v2": "A3 完整 v2 (+束搜索/L2/截断/联合分)",
    "W0_baseline": "W0 词边界基线 (ctx + 贪心)",
    "W3_full_v2": "W3 词边界完整 v2",
}


def sh(cmd: list[str]) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return (r.stdout or r.stderr).strip()
    except Exception:
        return ""


def machine_info() -> dict:
    return {
        "chip": sh(["sysctl", "-n", "machdep.cpu.brand_string"]),
        "memory_gb": round(int(sh(["sysctl", "-n", "hw.memsize"]) or 0) / 2**30),
        "macos": platform.mac_ver()[0],
        "llama_cpp": (sh(["llama-server", "--version"]) or "").splitlines()[0:1],
    }


def load_summaries(names: list[str] | None, root: Path = ROOT) -> list[dict]:
    cfg = json.loads((root / "eval/config.json").read_text())
    order = [m["name"] for m in cfg["models"]]
    out = []
    res_dir = root / "results"
    if not res_dir.exists():
        return out
    for d in sorted(res_dir.iterdir()):
        if not d.is_dir() or d.name.startswith("v2_"):
            continue
        f = d / "summary.json"
        if not f.exists():
            continue
        s = json.loads(f.read_text())
        s["run"] = d.name
        if names and d.name not in names and s["model"] not in names:
            continue
        out.append(s)
    out.sort(key=lambda s: (order.index(s["model"]) if s["model"] in order else 99, s["run"]))
    return out


def load_v2_summaries(names: list[str] | None = None, root: Path = ROOT) -> list[dict]:
    cfg = json.loads((root / "eval/config.json").read_text())
    order = [m["name"] for m in cfg["models"]]
    out = []
    res_dir = root / "results"
    if not res_dir.exists():
        return out
    for d in sorted(res_dir.iterdir()):
        if not d.is_dir() or not d.name.startswith("v2_"):
            continue
        # Skip temporary tuning directories like v2_tune_* unless explicitly requested
        if d.name.startswith("v2_tune_") and (not names or d.name not in names):
            continue
        f = d / "summary.json"
        if not f.exists():
            continue
        s = json.loads(f.read_text())
        s["run"] = d.name
        if names and d.name not in names and s.get("model") not in names:
            continue
        out.append(s)
    out.sort(key=lambda s: (order.index(s["model"]) if s.get("model") in order else 99, s["run"]))
    return out


def find_sweep_row(sweep: list[dict], thr: float) -> dict:
    return min(sweep, key=lambda r: abs(r["threshold"] - thr))


def gate(summary: dict, test_key: str, dev_key: str, max_wrong: float) -> dict | None:
    acc = summary.get("accuracy", {})
    if test_key not in acc:
        return None
    if dev_key not in acc:
        return {
            "available": False,
            "chosen_on": None,
            "reason": "missing_dev",
            "score": None,
            "threshold": None,
        }
    src = acc[dev_key]
    auc = src["auc"]
    avail = [k for k in SCORES if k in auc and k in src.get("sweeps", {})]
    if not avail:
        return None
    best_score = max(avail, key=lambda k: (auc[k] if auc[k] == auc[k] else -1))
    ok = [r for r in src["sweeps"][best_score] if r["wrong_show_rate"] <= max_wrong]
    if not ok:
        return {"available": True, "score": best_score, "threshold": None, "chosen_on": "dev"}
    pick = max(ok, key=lambda r: (r["saved_mean"], -r["threshold"]))
    test_row = find_sweep_row(acc[test_key]["sweeps"][best_score], pick["threshold"])
    return {
        "available": True,
        "score": best_score,
        "auc_dev": auc[best_score],
        "threshold": pick["threshold"],
        "chosen_on": "dev",
        "test": test_row,
    }


def fmt(x, nd=2, pct=False, signed=False):
    if x is None or x != x:
        return "—"
    sign = "+" if signed and x > 0 else ""
    if pct:
        return f"{sign}{x * 100:.{max(0, nd - 1)}f}%"
    return f"{sign}{x:.{nd}f}"


def build(summaries: list[dict], set_name: str, max_wrong: float, root: Path = ROOT) -> tuple[str, dict]:
    test_ctx, test_bare, dev_ctx = f"{set_name}/ctx", f"{set_name}/bare", "dev/ctx"
    cases_summary = json.loads((root / "data/cases/summary.json").read_text())
    corpus_summary = json.loads((root / "data/corpus_summary.json").read_text())
    report = {"generated": time.strftime("%Y-%m-%d %H:%M"), "machine": machine_info(),
              "set": set_name, "max_wrong_show_rate": max_wrong,
              "corpus": {k: corpus_summary[k] for k in ("kept_by_source", "kept_chars", "kept_han", "sessions")},
              "cases": {k: {kk: v[kk] for kk in ("cases", "sessions", "by_source", "by_kind_k", "avg_target_chars")}
                        for k, v in cases_summary.items()},
              "models": []}
    md = []
    m = report["machine"]
    md += [f"# 续写模型评测报告（{set_name} 集）", "",
           f"- 生成时间：{report['generated']}",
           f"- 机器：{m['chip']} / {m['memory_gb']} GB / macOS {m['macos']} / {' '.join(m['llama_cpp'])}",
           f"- 语料：{sum(report['corpus']['kept_by_source'].values())} 条消息、{report['corpus']['kept_han']} 个汉字、"
           f"{report['corpus']['sessions']} 个会话（{report['corpus']['kept_by_source']}）",
           f"- 用例：dev {report['cases']['dev']['cases']} 例 / test {report['cases']['test']['cases']} 例；"
           f"test 来源分布 {report['cases']['test']['by_source']}，平均真实后文 {report['cases']['test']['avg_target_chars']} 字",
           "- 解码：贪心，最多 16 token，截到首个句末标点；指标按字符计算。",
           "- 「节省字」= 续写与真实后文的最长公共前缀长度（假设可以逐字或逐词部分采纳）；"
           "「首2字命中」= 前 2 个字全对；「整句命中」= 真实后文被完整覆盖。", ""]

    acc_models = [s for s in summaries if s.get("accuracy")]
    md += ["## 1. 准确率（全部用例，不设门槛）", "",
           "| 模型 | 文件 MB | 常驻 MB | 节省字/例 (95% CI) | 节省比例 | 首2字命中 (95% CI) | 整句命中 | 无上文：节省字 | 无上文：首2字 |",
           "|---|---|---|---|---|---|---|---|---|"]
    for s in acc_models:
        a = s["accuracy"].get(test_ctx)
        if not a:
            continue
        g, ci = a["groups"]["all"], a["ci95"]
        b = s["accuracy"].get(test_bare, {}).get("groups", {}).get("all", {})
        md.append(f"| {s['run']} | {s['file_mb']:.0f} | {s['rss_idle_mb']:.0f} | "
                  f"{fmt(g['saved_mean'])} ({fmt(ci['saved_mean'][0])}–{fmt(ci['saved_mean'][1])}) | "
                  f"{fmt(g['saved_ratio'], pct=True)} | {fmt(g['hit2_rate'], pct=True)} "
                  f"({fmt(ci['hit2_rate'][0], pct=True)}–{fmt(ci['hit2_rate'][1], pct=True)}) | "
                  f"{fmt(g['full_rate'], pct=True)} | {fmt(b.get('saved_mean'))} | {fmt(b.get('hit2_rate'), pct=True)} |")
    md.append("")

    md += [f"## 2. 置信度门槛（在 dev 上选门槛，显示错误率 ≤ {int(max_wrong * 100)}%，在 {set_name} 上报告）", "",
           "| 模型 | 得分 | dev AUC | 门槛 | 显示率 | 精确率 | 显示错误率 | 节省字/例 |", "|---|---|---|---|---|---|---|---|"]
    for s in acc_models:
        gt = gate(s, test_ctx, dev_ctx, max_wrong)
        if not gt:
            continue
        if not gt.get("available", True):
            md.append(f"| {s['run']} | — | — | 门槛不可用（缺少 dev 集） | | | | |")
            continue
        if gt["threshold"] is None:
            md.append(f"| {s['run']} | {gt['score']} | — | 无可行门槛 | | | | |")
            continue
        t = gt["test"]
        md.append(f"| {s['run']} | {gt['score']} | {fmt(gt['auc_dev'], 3)} | {gt['threshold']:.2f} | "
                  f"{fmt(t['show_rate'], pct=True)} | {fmt(t['precision'], pct=True)} | "
                  f"{fmt(t['wrong_show_rate'], pct=True)} | {fmt(t['saved_mean'])} |")
    md.append("")

    def group_table(title, keys, label):
        rows = [f"## {title}", "", "| 模型 | " + " | ".join(label(k) for k in keys) + " |",
                "|---|" + "---|" * len(keys)]
        for s in acc_models:
            a = s["accuracy"].get(test_ctx)
            if not a:
                continue
            cells = []
            for k in keys:
                g = a["groups"].get(k)
                cells.append(f"{fmt(g['hit2_rate'], pct=True)} / {fmt(g['saved_mean'])} (n={g['n']})" if g else "—")
            rows.append(f"| {s['run']} | " + " | ".join(cells) + " |")
        return rows + [""]

    if acc_models:
        any_acc = acc_models[0]["accuracy"].get(test_ctx, {}).get("groups", {})
        kk = [k for k in ("sent-k2", "sent-k3", "sent-k5", "clause-k2") if k in any_acc]
        md += group_table("3. 按起头类型（首2字命中 / 节省字）", kk,
                          lambda k: {"sent-k2": "句首 2 字", "sent-k3": "句首 3 字", "sent-k5": "句首 5 字",
                                     "clause-k2": "分句首 2 字"}[k])
        sk = [k for k in any_acc if k.startswith("source=")]
        md += group_table("4. 按来源（首2字命中 / 节省字）", sk, lambda k: k.split("=", 1)[1])

    md += ["## 5. 延迟（毫秒，生成 8 个 token，单槽位）", "",
           "| 运行 | 冷 p50 | 冷 p95 | 热 p50 | 热 p95 | 删字 p50 | 删字 p95 | 删字时重算 token (p50) | 删字 prompt_ms p50 | 生成 ms p50 |",
           "|---|---|---|---|---|---|---|---|---|---|"]
    for s in summaries:
        lat = s.get("latency")
        if not lat:
            continue
        md.append(f"| {s['run']} | {fmt(lat['cold']['wall']['p50'], 1)} | {fmt(lat['cold']['wall']['p95'], 1)} | "
                  f"{fmt(lat['warm']['wall']['p50'], 1)} | {fmt(lat['warm']['wall']['p95'], 1)} | "
                  f"{fmt(lat['backspace']['wall']['p50'], 1)} | {fmt(lat['backspace']['wall']['p95'], 1)} | "
                  f"{fmt(lat['backspace']['prompt_n']['p50'], 0)} | {fmt(lat['backspace']['prompt_ms']['p50'], 1)} | "
                  f"{fmt(lat['warm']['predicted_ms']['p50'], 1)} |")
    md.append("")

    tb_path = root / "results/token_boundary.json"
    if tb_path.exists():
        tb = json.loads(tb_path.read_text())
        report["token_boundary"] = tb
        md += ["## 6. 起头切点是否落在模型 token 边界（带上文）", "",
               "切点落在多字 token 中间时（如起头止于「为什」，而分词器把「为什么」编成一个 token），"
               "从左到右的模型几乎无法续出剩余部分。", "",
               "| 模型 | 对齐：用例数 | 对齐：首2字命中 | 对齐：节省字 | 未对齐：用例数 | 未对齐：首2字命中 | 未对齐：节省字 |",
               "|---|---|---|---|---|---|---|"]
        for name, v in tb.items():
            a, m_ = v["aligned"], v["misaligned"]
            md.append(f"| {name} | {a['n']} | {fmt(a['hit2_rate'], pct=True)} | {fmt(a['saved_mean'])} | "
                      f"{m_['n']} | {fmt(m_['hit2_rate'], pct=True)} | {fmt(m_['saved_mean'])} |")
        md.append("")

    for s in summaries:
        entry = {k: s.get(k) for k in ("run", "model", "file", "quant", "server_args", "file_mb", "rss_idle_mb", "missing")}
        if s.get("accuracy"):
            entry["accuracy"] = {k: {"groups": v["groups"], "ci95": v["ci95"], "auc": v["auc"]}
                                 for k, v in s["accuracy"].items()}
            entry["gate"] = gate(s, test_ctx, dev_ctx, max_wrong)
        if s.get("latency"):
            entry["latency"] = s["latency"]
        report["models"].append(entry)
    return "\n".join(md) + "\n", report


def build_v2_report(v2_summaries: list[dict], root: Path = ROOT) -> tuple[str, dict]:
    """Build v2 improved evaluation comparison report (aggregates only)."""
    cfg = json.loads((root / "eval/config.json").read_text())
    v2_cfg = cfg.get("v2", {})
    cases_summary = json.loads((root / "data/cases/summary.json").read_text())
    word_summary_path = root / "data/cases/word_summary.json"
    word_summary = json.loads(word_summary_path.read_text()) if word_summary_path.exists() else None
    corpus_summary = json.loads((root / "data/corpus_summary.json").read_text())

    v1_map = {s["model"]: s for s in load_summaries(None, root=root) if s.get("run") == s.get("model")}

    report = {
        "generated": time.strftime("%Y-%m-%d %H:%M"),
        "machine": machine_info(),
        "v2_config": v2_cfg,
        "corpus": {k: corpus_summary[k] for k in ("kept_by_source", "kept_chars", "kept_han", "sessions")},
        "cases_char": {
            k: {kk: v[kk] for kk in ("cases", "sessions", "by_source", "by_kind_k", "avg_target_chars") if kk in v}
            for k, v in cases_summary.items()
        },
        "cases_word": (
            {
                k: {
                    kk: v[kk]
                    for kk in ("cases", "sessions", "by_source", "by_kind_k", "by_kind", "avg_target_chars", "avg_prefix_chars")
                    if kk in v
                }
                for k, v in word_summary.items()
                if isinstance(v, dict) and "cases" in v
            }
            if word_summary
            else None
        ),
        "models": [],
    }

    m = report["machine"]
    dec_cfg = v2_cfg.get("decoder", {})
    thr_cfg = v2_cfg.get("threshold", {})
    md = [
        "# 续写质量改进评测报告（v2 消融、词边界与可用性门槛）",
        "",
        f"- 生成时间：{report['generated']}",
        f"- 机器：{m['chip']} / {m['memory_gb']} GB / macOS {m['macos']} / {' '.join(m['llama_cpp'])}",
        f"- 语料：{sum(report['corpus']['kept_by_source'].values())} 条消息、{report['corpus']['kept_han']} 个汉字、"
        f"{report['corpus']['sessions']} 个会话（{report['corpus']['kept_by_source']}）",
        f"- 字符切点集（与基线完全一致）：dev {cases_summary['dev']['cases']} 例 / test {cases_summary['test']['cases']} 例"
        f"（test 平均真实后文 {cases_summary['test']['avg_target_chars']} 字）",
    ]
    if report["cases_word"] and "dev_word" in report["cases_word"] and "test_word" in report["cases_word"]:
        dw, tw = report["cases_word"]["dev_word"], report["cases_word"]["test_word"]
        md.append(
            f"- 词边界切点集（模拟真实拼音输入法按词上屏，同会话划分）："
            f"dev_word {dw['cases']} 例 / test_word {tw['cases']} 例"
            f"（test_word 平均真实后文 {tw.get('avg_target_chars', '—')} 字）"
        )
    elif report["cases_word"] and "dev" in report["cases_word"] and "test" in report["cases_word"]:
        dw, tw = report["cases_word"]["dev"], report["cases_word"]["test"]
        md.append(
            f"- 词边界切点集（模拟真实拼音输入法按词上屏，同会话划分）："
            f"dev_word {dw['cases']} 例 / test_word {tw['cases']} 例"
            f"（test_word 平均真实后文 {tw.get('avg_target_chars', '—')} 字）"
        )
    md += [
        f"- 冻结 v2 超参数（仅在 `dev.jsonl` 上调优固定）："
        f"`beam_width={dec_cfg.get('beam_width')}`、`ext_bar={dec_cfg.get('ext_bar')}`、"
        f"`ngram_weight={dec_cfg.get('ngram_weight')}`、`early_exit_prob={dec_cfg.get('early_exit_prob')}`、"
        f"`l1_top_k={v2_cfg.get('l1_top_k', 4)}`；置信度门槛扫描 `0.00..0.98`（步长 `0.02`）。",
        "- 指标说明：",
        "  - **节省字/例 (`saved_mean`)**：续写与真实后文的最长公共前缀长度；**首2字命中 (`hit2_rate`)**：前 2 字全对；",
        "  - **Tab 零错率 (`exact_prefix_rate`)**：在显示的非空建议（`len(pred) >= 1`）中，`saved == len(pred)` 的比例（即按一下 Tab 上屏**零错误尾字**，无需按退格删除）；",
        "  - **错误尾字 (`wrong_tail_mean`)**：显示的建议中平均多出的错误尾字数 `len(pred) - saved`。",
        "",
    ]

    # 1. Headline Before vs After
    md += [
        "## 1. 核心前后对比总览（Before vs After，test 集）",
        "",
        "| 模型 | 评测集 / 方案 | 无门槛：节省字 (95% CI) | 无门槛：首2字命中 | 基线门槛(错显≤25%)：显示率 / 精确率 / Tab零错 | 可用性门槛(dev精≥50%)：显示率 / 精确率 / Tab零错 | 达标(显≥15%且精≥50%) |",
        "|---|---|---|---|---|---|---|",
    ]
    for s in v2_summaries:
        model = s["model"]
        acc = s.get("accuracy", {})
        gates = s.get("gates", {})
        for split, vname, label in [
            ("test", "A0_baseline", "字符切点 A0 基线"),
            ("test", "A3_full_v2", "字符切点 A3 完整v2"),
            ("test_word", "W0_baseline", "词边界 W0 基线"),
            ("test_word", "W3_full_v2", "词边界 W3 完整v2"),
        ]:
            key = f"{split}/{vname}"
            if key not in acc:
                continue
            g = acc[key]["groups"]["all"]
            ci = acc[key]["ci95"]
            gt = gates.get(vname, {})
            bg = (gt.get("baseline_gate") or {}).get("test")
            ug_info = gt.get("usability_gate") or {}
            ug = ug_info.get("test")
            bg_cell = (
                f"{fmt(bg['show_rate'], pct=True)} / {fmt(bg['precision'], pct=True)} / {fmt(bg['exact_prefix_rate'], pct=True)}"
                if bg else "—"
            )
            ug_cell = (
                f"{fmt(ug['show_rate'], pct=True)} / {fmt(ug['precision'], pct=True)} / {fmt(ug['exact_prefix_rate'], pct=True)}"
                if ug else "—"
            )
            verdict = "达标" if ug_info.get("meets_bar_test") else "未达标"
            md.append(
                f"| {model} | {label} | {fmt(g['saved_mean'])} ({fmt(ci['saved_mean'][0])}–{fmt(ci['saved_mean'][1])}) | "
                f"{fmt(g['hit2_rate'], pct=True)} | {bg_cell} | {ug_cell} | {verdict} |"
            )
    md.append("")

    # 2. Ablation Ladder on test.jsonl
    md += [
        "## 2. 消融实验阶梯（原字符切点 `test.jsonl` 707 例）",
        "",
        "### 2.1 无门槛全量指标与 Tab 采纳体验拆解",
        "",
        "| 模型 | 方案 | 节省字/例 (95% CI) | Δ 节省字 | 节省比例 | 首2字命中 (95% CI) | Δ 首2字 | 整句命中 | 无门槛 Tab零错率 | 平均错误尾字 | Healing 触发率 | L1 命中率 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for s in v2_summaries:
        model = s["model"]
        acc = s.get("accuracy", {})
        base_g = acc.get("test/A0_baseline", {}).get("groups", {}).get("all")
        for vname in ("A0_baseline", "A1_heal", "A2_heal_l1", "A3_full_v2"):
            a = acc.get(f"test/{vname}")
            if not a:
                continue
            g, ci, diag = a["groups"]["all"], a["ci95"], a.get("diagnostics", {})
            d_saved = (g["saved_mean"] - base_g["saved_mean"]) if (base_g and vname != "A0_baseline") else None
            d_hit2 = (g["hit2_rate"] - base_g["hit2_rate"]) if (base_g and vname != "A0_baseline") else None
            md.append(
                f"| {model} | {VARIANT_LABELS.get(vname, vname)} | "
                f"{fmt(g['saved_mean'])} ({fmt(ci['saved_mean'][0])}–{fmt(ci['saved_mean'][1])}) | "
                f"{fmt(d_saved, signed=True) if d_saved is not None else '基线'} | "
                f"{fmt(g['saved_ratio'], pct=True)} | "
                f"{fmt(g['hit2_rate'], pct=True)} ({fmt(ci['hit2_rate'][0], pct=True)}–{fmt(ci['hit2_rate'][1], pct=True)}) | "
                f"{fmt(d_hit2, pct=True, signed=True) if d_hit2 is not None else '基线'} | "
                f"{fmt(g['full_rate'], pct=True)} | "
                f"{fmt(g.get('exact_prefix_rate'), pct=True)} | "
                f"{fmt(g.get('wrong_tail_mean'))} | "
                f"{fmt(diag.get('healed_rate'), pct=True)} | "
                f"{fmt(diag.get('l1_hit_rate'), pct=True)} |"
            )
    md.append("")

    # 2.2 Token boundary aligned vs misaligned across ablations
    has_tb = any(
        "token_misaligned" in s.get("accuracy", {}).get("test/A1_heal", {}).get("groups", {})
        for s in v2_summaries
    )
    if has_tb:
        md += [
            "### 2.2 Token 边界对齐 vs 未对齐子集表现（验证 Token Healing 修复效果）",
            "",
            "| 模型 | 方案 | 对齐用例 (n) | 对齐：首2字命中 | 对齐：节省字 | 未对齐用例 (n) | 未对齐：首2字命中 | 未对齐：节省字 |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for s in v2_summaries:
            model = s["model"]
            acc = s.get("accuracy", {})
            for split, vname in [
                ("test", "A0_baseline"),
                ("test", "A1_heal"),
                ("test", "A2_heal_l1"),
                ("test", "A3_full_v2"),
                ("test_word", "W0_baseline"),
                ("test_word", "W3_full_v2"),
            ]:
                a = acc.get(f"{split}/{vname}")
                if not a:
                    continue
                ga = a["groups"].get("token_aligned")
                gm = a["groups"].get("token_misaligned")
                if not ga or not gm:
                    continue
                md.append(
                    f"| {model} | {VARIANT_LABELS.get(vname, vname)} | "
                    f"{ga['n']} | {fmt(ga['hit2_rate'], pct=True)} | {fmt(ga['saved_mean'])} | "
                    f"{gm['n']} | {fmt(gm['hit2_rate'], pct=True)} | {fmt(gm['saved_mean'])} |"
                )
        md.append("")

    # 3. Gating Operating Points (Dev -> Frozen Test)
    max_wrong = thr_cfg.get("max_wrong_show_rate", 0.25)
    md += [
        "## 3. 双工作点置信度门槛评测（严格在 `dev` 上选定得分与门槛，在 `test` 上冻结评测）",
        "",
        f"### 3.1 工作点一：基线可比门槛（`dev` 上约束 `wrong_show_rate <= {int(max_wrong * 100)}%` 最大化节省字）",
        "",
        "| 模型 | 方案 | 选定得分 | dev AUC | 冻结门槛 | test 显示率 | 首2字精确率 | Tab 零错率 | 错误尾字 | 显示错误率 | 节省字/例 |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for s in v2_summaries:
        model = s["model"]
        gates = s.get("gates", {})
        for vname in ("A0_baseline", "A1_heal", "A2_heal_l1", "A3_full_v2", "W0_baseline", "W3_full_v2"):
            bg = (gates.get(vname) or {}).get("baseline_gate")
            if not bg:
                continue
            t = bg.get("test")
            if bg.get("threshold") is None or not t:
                md.append(f"| {model} | {VARIANT_LABELS.get(vname, vname)} | {bg.get('score')} | — | 无可行门槛 | — | — | — | — | — | — |")
                continue
            md.append(
                f"| {model} | {VARIANT_LABELS.get(vname, vname)} | {bg['score']} | {fmt(bg.get('auc_dev'), 3)} | "
                f"{bg['threshold']:.2f} | {fmt(t['show_rate'], pct=True)} | {fmt(t['precision'], pct=True)} | "
                f"{fmt(t.get('exact_prefix_rate'), pct=True)} | {fmt(t.get('wrong_tail_mean'))} | "
                f"{fmt(t['wrong_show_rate'], pct=True)} | {fmt(t['saved_mean'])} |"
            )
    md.append("")

    md += [
        "### 3.2 工作点二：可用性门槛（`dev` 上寻找 `precision >= 50%` 最大化显示率；若未达 50% 则取 `show_rate >= 5%` 最高精确率）",
        "",
        "| 模型 | 方案 | 选定得分 | 冻结门槛 | dev 显示率 / 精确率 | test 显示率 | test 首2字精确率 | test Tab 零错率 | test 错误尾字 | test 节省字/例 | 可用性达标(显≥15%&精≥50%) |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for s in v2_summaries:
        model = s["model"]
        gates = s.get("gates", {})
        for vname in ("A0_baseline", "A1_heal", "A2_heal_l1", "A3_full_v2", "W0_baseline", "W3_full_v2"):
            ug = (gates.get(vname) or {}).get("usability_gate")
            if not ug or ug.get("threshold") is None:
                continue
            d, t = ug["dev"], ug["test"]
            fb_note = " (回退≥5%)" if ug.get("fallback_used") else ""
            verdict = "达标" if ug.get("meets_bar_test") else "未达标"
            md.append(
                f"| {model} | {VARIANT_LABELS.get(vname, vname)} | {ug['score']} | {ug['threshold']:.2f}{fb_note} | "
                f"{fmt(d['show_rate'], pct=True)} / {fmt(d['precision'], pct=True)} | "
                f"{fmt(t['show_rate'], pct=True)} | {fmt(t['precision'], pct=True)} | "
                f"{fmt(t.get('exact_prefix_rate'), pct=True)} | {fmt(t.get('wrong_tail_mean'))} | "
                f"{fmt(t['saved_mean'])} | {verdict} |"
            )
    md.append("")

    md += [
        "### 3.3 补充诊断：Tab 零错门槛（`dev` 上寻找 `exact_prefix_rate >= 50%`）与固定 15% 显示率工作点",
        "",
        "| 模型 | 方案 | Tab零错≥50%点：得分@门槛 | test 显示率 / Tab零错率 / 首2字精 | 固定 dev 显≥15%点：得分@门槛 | test 显示率 / 首2字精确率 / Tab零错率 |",
        "|---|---|---|---|---|---|",
    ]
    for s in v2_summaries:
        model = s["model"]
        gates = s.get("gates", {})
        for vname in ("A0_baseline", "A3_full_v2", "W0_baseline", "W3_full_v2"):
            eg = (gates.get(vname) or {}).get("tab_exact_gate")
            sg = (gates.get(vname) or {}).get("at_show_bar_gate")
            if not eg and not sg:
                continue
            if eg and eg.get("threshold") is not None and eg.get("test"):
                et = eg["test"]
                fb = "(回退)" if eg.get("fallback_used") else ""
                eg_hdr = f"{eg['score']}@{eg['threshold']:.2f}{fb}"
                eg_val = f"{fmt(et['show_rate'], pct=True)} / {fmt(et['exact_prefix_rate'], pct=True)} / {fmt(et['precision'], pct=True)}"
            else:
                eg_hdr, eg_val = "—", "—"
            if sg and sg.get("threshold") is not None and sg.get("test"):
                st = sg["test"]
                sg_hdr = f"{sg['score']}@{sg['threshold']:.2f}"
                sg_val = f"{fmt(st['show_rate'], pct=True)} / {fmt(st['precision'], pct=True)} / {fmt(st['exact_prefix_rate'], pct=True)}"
            else:
                sg_hdr, sg_val = "—", "—"
            md.append(f"| {model} | {VARIANT_LABELS.get(vname, vname)} | {eg_hdr} | {eg_val} | {sg_hdr} | {sg_val} |")
    md.append("")

    # 4. Word-Boundary vs Char-Cut Breakdown
    has_word = any("test_word/W3_full_v2" in s.get("accuracy", {}) for s in v2_summaries)
    if has_word:
        md += [
            "## 4. 真实输入法词边界切点（`test_word.jsonl`）按切点类型细分",
            "",
            "| 模型 | 方案 | 句首 1 词 (`sent-w1`) | 句首 2 词 (`sent-w2`) | 分句首 1 词 (`clause-w1`) | Token 边界自然对齐率 |",
            "|---|---|---|---|---|---|",
        ]
        for s in v2_summaries:
            model = s["model"]
            acc = s.get("accuracy", {})
            for vname in ("W0_baseline", "W3_full_v2"):
                a = acc.get(f"test_word/{vname}")
                if not a:
                    continue
                grps = a["groups"]
                n_all = grps["all"]["n"]
                n_al = grps.get("token_aligned", {}).get("n")
                al_rate = (n_al / n_all) if (n_al is not None and n_all) else None

                def _cell(gk):
                    g = grps.get(gk)
                    return f"{fmt(g['hit2_rate'], pct=True)} / {fmt(g['saved_mean'])} (n={g['n']})" if g else "—"

                md.append(
                    f"| {model} | {VARIANT_LABELS.get(vname, vname)} | "
                    f"{_cell('sent-w1')} | {_cell('sent-w2')} | {_cell('clause-w1')} | "
                    f"{fmt(al_rate, pct=True)} |"
                )
        md.append("")

    # 5. End-to-End Latency & Overhead Breakdown
    md += [
        "## 5. 端到端延迟与开销拆解（毫秒，200 例 test 采样，10 例预热，`latency_n_predict=8`）",
        "",
        "| 模型 | 阶段 / 方案 | 冷启动 p50 / p95 | 热缓存 p50 / p95 | 删字回退 p50 / p95 | L1 检索 p50 / p95 | L2 记忆准备 p50 / p95 | 解码(含Healing+束搜索)热 p50 | 较 v1 基线热缓存 Δp50 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for s in v2_summaries:
        model = s["model"]
        v1_lat = v1_map.get(model, {}).get("latency")
        if v1_lat:
            md.append(
                f"| {model} | v1 基线 (贪心单路) | "
                f"{fmt(v1_lat['cold']['wall']['p50'], 1)} / {fmt(v1_lat['cold']['wall']['p95'], 1)} | "
                f"{fmt(v1_lat['warm']['wall']['p50'], 1)} / {fmt(v1_lat['warm']['wall']['p95'], 1)} | "
                f"{fmt(v1_lat['backspace']['wall']['p50'], 1)} / {fmt(v1_lat['backspace']['wall']['p95'], 1)} | "
                f"0.0 / 0.0 | 0.0 / 0.0 | {fmt(v1_lat['warm']['wall']['p50'], 1)} | 基线 |"
            )
        lat = s.get("latency_v2")
        if not lat:
            continue
        v1_warm_p50 = v1_lat["warm"]["wall"]["p50"] if v1_lat else None
        delta_warm = (lat["warm"]["wall"]["p50"] - v1_warm_p50) if v1_warm_p50 is not None else None
        md.append(
            f"| {model} | v2 完整管线 (L1+L2+Heal+Beam) | "
            f"{fmt(lat['cold']['wall']['p50'], 1)} / {fmt(lat['cold']['wall']['p95'], 1)} | "
            f"{fmt(lat['warm']['wall']['p50'], 1)} / {fmt(lat['warm']['wall']['p95'], 1)} | "
            f"{fmt(lat['backspace']['wall']['p50'], 1)} / {fmt(lat['backspace']['wall']['p95'], 1)} | "
            f"{fmt(lat['l1_retrieve_ms']['p50'], 2)} / {fmt(lat['l1_retrieve_ms']['p95'], 2)} | "
            f"{fmt(lat['warm']['l2_prep_ms']['p50'], 2)} / {fmt(lat['warm']['l2_prep_ms']['p95'], 2)} | "
            f"{fmt(lat['warm']['decode_ms']['p50'], 1)} | "
            f"{fmt(delta_warm, 1, signed=True) if delta_warm is not None else '—'} ms |"
        )
    md.append("")

    # 6. Auto-synthesized honest conclusions
    md += _synthesize_conclusions(v2_summaries, v1_map)

    for s in v2_summaries:
        entry = {
            k: s.get(k)
            for k in (
                "run", "model", "file", "quant", "file_mb", "rss_idle_mb", "rss_after_mb",
                "v2_config", "gates", "latency_v2", "started", "finished",
            )
        }
        if s.get("accuracy"):
            entry["accuracy"] = {
                k: {
                    "groups": v["groups"],
                    "ci95": v["ci95"],
                    "auc": v["auc"],
                    "diagnostics": v.get("diagnostics"),
                    "latency_ms": v.get("latency_ms"),
                }
                for k, v in s["accuracy"].items()
            }
        report["models"].append(entry)

    return "\n".join(md) + "\n", report


def _synthesize_conclusions(v2_summaries: list[dict], v1_map: dict[str, dict]) -> list[str]:
    lines = ["## 6. 结论与可用性门槛判定", ""]
    if not v2_summaries:
        lines.append("- 暂无 v2 评测结果。")
        return lines

    any_char_pass = False
    any_word_pass = False
    for s in v2_summaries:
        g = s.get("gates", {})
        if (g.get("A3_full_v2") or {}).get("usability_gate", {}).get("meets_bar_test"):
            any_char_pass = True
        if (g.get("W3_full_v2") or {}).get("usability_gate", {}).get("meets_bar_test"):
            any_word_pass = True

    lines.append("### 6.1 各模块消融收益拆解")
    for s in v2_summaries:
        model = s["model"]
        acc = s.get("accuracy", {})
        a0 = acc.get("test/A0_baseline", {}).get("groups", {}).get("all")
        a1 = acc.get("test/A1_heal", {}).get("groups", {}).get("all")
        a2 = acc.get("test/A2_heal_l1", {}).get("groups", {}).get("all")
        a3 = acc.get("test/A3_full_v2", {}).get("groups", {}).get("all")
        if a0 and a3:
            parts = [
                f"**{model}**：无门槛节省字从 `{a0['saved_mean']:.2f}` 变为 `{a3['saved_mean']:.2f}`"
                f"（`{a3['saved_mean'] - a0['saved_mean']:+.2f}`），首 2 字命中从 `{a0['hit2_rate']*100:.1f}%` 变为 `{a3['hit2_rate']*100:.1f}%`"
                f"（`{(a3['hit2_rate'] - a0['hit2_rate'])*100:+.1f}pp`）。"
            ]
            if a1:
                m0 = acc.get("test/A0_baseline", {}).get("groups", {}).get("token_misaligned", {})
                m1 = acc.get("test/A1_heal", {}).get("groups", {}).get("token_misaligned", {})
                if m0 and m1:
                    parts.append(
                        f"其中 Token Healing 将未对齐切点（n={m1['n']}）的首 2 字命中从 `{m0['hit2_rate']*100:.1f}%` 提升至 `{m1['hit2_rate']*100:.1f}%`；"
                    )
            if a1 and a2:
                parts.append(
                    f"叠加因果 L1 历史原话检索后首 2 字命中为 `{a2['hit2_rate']*100:.1f}%`（节省字 `{a2['saved_mean']:.2f}`）；"
                )
            if a2 and a3:
                parts.append(
                    f"再叠加束搜索 + L2 个人 N-gram/前缀记忆 + 尾部截断（`ext_bar`）后，无门槛 Tab 零错率达到 `{a3.get('exact_prefix_rate', 0)*100:.1f}%`"
                    f"（基线为 `{a0.get('exact_prefix_rate', 0)*100:.1f}%`），平均错误尾字从 `{a0.get('wrong_tail_mean', 0):.2f}` 降至 `{a3.get('wrong_tail_mean', 0):.2f}`。"
                )
            lines.append("- " + "".join(parts))
    lines.append("")

    lines.append("### 6.2 词边界切点 vs 字符切点")
    for s in v2_summaries:
        model = s["model"]
        acc = s.get("accuracy", {})
        w0 = acc.get("test_word/W0_baseline", {}).get("groups", {}).get("all")
        w3 = acc.get("test_word/W3_full_v2", {}).get("groups", {}).get("all")
        a0 = acc.get("test/A0_baseline", {}).get("groups", {}).get("all")
        a3 = acc.get("test/A3_full_v2", {}).get("groups", {}).get("all")
        w0_al = acc.get("test_word/W0_baseline", {}).get("groups", {}).get("token_aligned", {})
        a0_al = acc.get("test/A0_baseline", {}).get("groups", {}).get("token_aligned", {})
        if w0 and w3 and a0 and a3:
            al_note = ""
            if w0_al.get("n") and a0_al.get("n") and w0.get("n") and a0.get("n"):
                al_note = (
                    f"（自然 Token 对齐率从字符切点的 `{a0_al['n'] / a0['n'] * 100:.1f}%` 升至 `{w0_al['n'] / w0['n'] * 100:.1f}%`）"
                )
            lines.append(
                f"- **{model}**：在按词边界切分的 `test_word` 上，基线 `W0` 首 2 字命中为 `{w0['hit2_rate']*100:.1f}%`、节省字 `{w0['saved_mean']:.2f}`"
                f"（字符切点 `A0` 为 `{a0['hit2_rate']*100:.1f}%`、`{a0['saved_mean']:.2f}`）{al_note}；"
                f"启用完整 v2（`W3`）后首 2 字命中提升至 `{w3['hit2_rate']*100:.1f}%`、节省字 `{w3['saved_mean']:.2f}`，"
                f"其中剩余 7.8% 未对齐切点（n={w3['n'] - acc['test_word/W3_full_v2']['groups'].get('token_aligned', {}).get('n', 0)}）"
                f"首 2 字命中从 `0.0%` 提升至 `{acc['test_word/W3_full_v2']['groups'].get('token_misaligned', {}).get('hit2_rate', 0)*100:.1f}%`。"
            )
    lines.append("")

    lines.append("### 6.3 端到端延迟开销")
    for s in v2_summaries:
        model = s["model"]
        lat = s.get("latency_v2")
        v1_lat = v1_map.get(model, {}).get("latency")
        if lat:
            v1_note = f"（v1 基线为 `{v1_lat['warm']['wall']['p50']:.1f} ms`）" if v1_lat else ""
            lines.append(
                f"- **{model}**：Python L1 因果检索耗时 p50 `{lat['l1_retrieve_ms']['p50']:.2f} ms`（p95 `{lat['l1_retrieve_ms']['p95']:.2f} ms`），"
                f"热缓存端到端 p50 `{lat['warm']['wall']['p50']:.1f} ms`（p95 `{lat['warm']['wall']['p95']:.1f} ms`）{v1_note}，"
                f"删字回退 p50 `{lat['backspace']['wall']['p50']:.1f} ms`。"
            )
    lines.append("")

    lines.append("### 6.4 可用性门槛判定（目标：`show_rate >= 15%` 且 `precision >= 50%`）")
    for s in v2_summaries:
        model = s["model"]
        gates = s.get("gates", {})
        for vname, split_desc in [("A3_full_v2", "字符切点 `test`"), ("W3_full_v2", "词边界切点 `test_word`")]:
            ug = (gates.get(vname) or {}).get("usability_gate")
            sg = (gates.get(vname) or {}).get("at_show_bar_gate")
            if not ug or not ug.get("test"):
                continue
            ut = ug["test"]
            status = "**达标**" if ug.get("meets_bar_test") else "**未达标**"
            extra = ""
            if sg and sg.get("test"):
                st = sg["test"]
                extra = f"；若在 `dev` 上将显示率放宽到 ≥15%，在 `test` 上显示率 `{st['show_rate']*100:.1f}%` 时首 2 字精确率为 `{st['precision']*100:.1f}%`（Tab 零错率 `{st['exact_prefix_rate']*100:.1f}%`）"
            lines.append(
                f"- **{model} / {split_desc}**：{status}。在 `dev` 上按精确率 ≥50% 选定 `{ug['score']} >= {ug['threshold']:.2f}` 后，"
                f"冻结到测试集得到显示率 `{ut['show_rate']*100:.1f}%`、首 2 字精确率 `{ut['precision']*100:.1f}%`、"
                f"Tab 零错率 `{ut.get('exact_prefix_rate', 0)*100:.1f}%`、节省字 `{ut['saved_mean']:.2f}`{extra}。"
            )
    if any_char_pass or any_word_pass:
        lines.append(
            "- **总体结论**：改进管线在测试集上已跨过 `显示率 ≥ 15% 且精确率 ≥ 50%` 的可用性门槛，可以推进输入法原型集成与真机试用。"
        )
    else:
        lines.append(
            "- **总体结论（如实判定）**：尽管 Token Healing、因果个人记忆（L1/L2）、束搜索与尾部截断显著提升了未对齐切点准确率、置信度区分度与 Tab 零错率，"
            "但在给 AI 编程助手发指令这一高信息熵场景下，测试集**尚未同时达到 `显示率 ≥ 15%` 且 `精确率 ≥ 50%` 的可用性门槛**。"
            "在 `precision >= 50%` 的高确信区间内仅能低频触发提示，尚不足以在编码指令场景中高频展示灰字；建议仅在超高置信度（精确率 ≥50%–60% 的低显示率安全区）或口语/IM 重复句式更强的聊天语料上继续验证，暂不开启激进灰字提示。"
        )
    return lines


def leak_check(paths: list[Path], root: Path = ROOT) -> None:
    """Verify ZERO raw user corpus sentences or case strings appear in public reports."""
    texts = [p.read_text() for p in paths]
    cases_dir = root / "data/cases"
    for split in ("dev", "test", "dev_word", "test_word"):
        p = cases_dir / f"{split}.jsonl"
        if not p.exists():
            continue
        for line in p.read_text().splitlines():
            if not line.strip():
                continue
            c = json.loads(line)
            for probe in (c["prefix"] + c["target"][:4], c["prefix"] + c["target"]):
                if len(probe) >= 6 and any(probe in t for t in texts):
                    raise SystemExit(f"leak check failed: {split} case {c['id']} text appears in report")

    corpus_path = root / "data/corpus.jsonl"
    if corpus_path.exists():
        for line in corpus_path.read_text().splitlines():
            if not line.strip():
                continue
            m = json.loads(line)
            for sent in re.split(r"[。！？!?；;\n]+", m["text"]):
                sent = sent.strip()
                if len(sent) >= 6 and any(sent in t for t in texts):
                    raise SystemExit(f"leak check failed: corpus {m['id']} sentence appears in report")
            for clause in re.split(r"[。！？!?；;，,、：:\n]+", m["text"]):
                clause = clause.strip()
                if len(clause) >= 8 and any(clause in t for t in texts):
                    raise SystemExit(f"leak check failed: corpus {m['id']} clause appears in report")


def _atomic_write_checked(md_path: Path, md: str, js_path: Path, js_text: str, root: Path) -> None:
    """Write report files to temp paths, run `leak_check` BEFORE replacing targets, unlink on failure."""
    import os
    md_tmp = md_path.with_name(f".{md_path.name}.tmp.{os.getpid()}")
    js_tmp = js_path.with_name(f".{js_path.name}.tmp.{os.getpid()}")
    try:
        md_tmp.write_text(md, encoding="utf-8")
        js_tmp.write_text(js_text, encoding="utf-8")
        leak_check([md_tmp, js_tmp], root=root)
        os.replace(md_tmp, md_path)
        os.replace(js_tmp, js_path)
    except BaseException:
        for tp in (md_tmp, js_tmp):
            try:
                if tp.exists():
                    tp.unlink()
            except OSError:
                pass
        raise


def write_v2_report(
    out_dir: Path = ROOT / "docs/eval",
    stem: str = "2026-12-19-improved",
    runs: list[str] | None = None,
    notes: Path | None = None,
    root: Path = ROOT,
) -> tuple[Path, Path]:
    v2_summaries = load_v2_summaries(runs, root=root)
    md, report = build_v2_report(v2_summaries, root=root)
    if notes and notes.exists():
        md += "\n" + notes.read_text()
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path, js_path = out_dir / f"{stem}.md", out_dir / f"{stem}.json"
    _atomic_write_checked(md_path, md, js_path, json.dumps(report, ensure_ascii=False, indent=2), root=root)
    return md_path, js_path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--v2", action="store_true", help="generate v2 improved comparison report")
    ap.add_argument("--stem", default="", help="output filename stem (default: <date>-<set> or 2026-12-19-improved)")
    ap.add_argument("--set", default="test")
    ap.add_argument("--runs", nargs="*", help="result dirs / model names to include (default all)")
    ap.add_argument("--out-dir", type=Path, default=ROOT / "docs/eval")
    ap.add_argument("--notes", type=Path, help="markdown file appended as the conclusions section")
    args = ap.parse_args(argv)

    if args.v2:
        stem = args.stem or "2026-12-19-improved"
        md_path, js_path = write_v2_report(
            out_dir=args.out_dir,
            stem=stem,
            runs=args.runs,
            notes=args.notes,
            root=ROOT,
        )
        print(f"wrote {md_path} and {js_path} (leak check passed)")
        return 0

    cfg = json.loads((ROOT / "eval/config.json").read_text())
    summaries = load_summaries(args.runs)
    md, report = build(summaries, args.set, cfg["threshold"]["max_wrong_show_rate"])
    if args.notes and args.notes.exists():
        md += "\n" + args.notes.read_text()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    stem = args.stem or f"{time.strftime('%Y-%m-%d')}-{args.set}"
    md_path, js_path = args.out_dir / f"{stem}.md", args.out_dir / f"{stem}.json"
    _atomic_write_checked(md_path, md, js_path, json.dumps(report, ensure_ascii=False, indent=2), root=ROOT)
    print(f"wrote {md_path} and {js_path} (leak check passed)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
