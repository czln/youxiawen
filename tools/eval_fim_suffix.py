#!/usr/bin/env python3
"""Live benchmark for Mid-Sentence Cursor Suffix-Aware FIM Completion & Bidirectional Reranking.

Evaluates 40 zero-PII synthetic cases across 4 groups:
  - A. Mid-sentence FIM insertion, mid-identifier dedup, and already-present suppression (12 cases)
  - B. Bidirectional `/rerank` with `suffix` (including empty-prefix start-of-line edits) (14 cases)
  - C. Below-cursor pasted-block identifier completion (Tier 1.5, < 2ms) (8 cases)
  - D. End-of-line (`suffix=""`) regression & unit/resource safety summary (6 direct + live eval_rerank 60 + eval_identifier 50)

Writes docs/eval/2026-12-20-fim-suffix.md (zero PII, verified by eval_report.leak_check).
"""
from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from decoder import trim_suffix_overlap  # noqa: E402
import eval_identifier as ei  # noqa: E402
import eval_report as erp  # noqa: E402
import eval_rerank as err_mod  # noqa: E402

ROOT = TOOLS_DIR.parent
DEFAULT_BASE = "http://127.0.0.1:18181"
DEFAULT_OUT = ROOT / "docs" / "eval" / "2026-12-20-fim-suffix.md"


def post_json(url: str, payload: dict) -> tuple[dict, float]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read())
    return data, (time.perf_counter() - t0) * 1000.0


def percentile(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    idx = q * (len(s) - 1)
    lo, hi = math.floor(idx), math.ceil(idx)
    return s[lo] + (s[hi] - s[lo]) * (idx - lo)


# Group A: Mid-sentence insertion, mid-identifier dedup, overlap/already-present suppression (12 cases)
GROUP_A: list[tuple[str, dict, str]] = [
    # (label, payload, check_mode: "non_dup" | "eq:..." | "hidden")
    ("mid_log_insert", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "这次演练结束后，把", "suffix": "归档后再检查校验值"}, "pos_non_dup"),
    ("mid_ident_ext_dedup", {"app": "com.google.antigravity", "history": [], "in_msg": "检查 AICompletionClient.swift", "prefix": "打开 AICompletion", "suffix": ".swift"}, "eq:Client"),
    ("mid_ident_py_dedup", {"app": "com.google.antigravity", "history": [], "in_msg": "修改 tools/ai_daemon.py", "prefix": "查看 tools/ai_", "suffix": ".py"}, "eq:daemon"),
    ("mid_ident_route_dedup", {"app": "com.google.antigravity", "history": [], "in_msg": "检查接口 /predict", "prefix": "请求 /pre", "suffix": "dict"}, "hidden"),
    ("mid_ident_already_done", {"app": "com.google.antigravity", "history": [], "in_msg": "检查 AICompletionClient.swift", "prefix": "打开 AICompletionClient", "suffix": ".swift"}, "hidden"),
    ("mid_ident_flag_dedup", {"app": "com.google.antigravity", "history": [], "in_msg": "加上参数 --no-webui", "prefix": "传入 --no", "suffix": "-webui"}, "hidden"),
    ("mid_ident_partial_suf", {"app": "com.google.antigravity", "history": [], "in_msg": "查看 SquirrelInputController.swift", "prefix": "打开 Squirrel", "suffix": "Controller.swift"}, "eq:Input"),
    ("mid_ident_snake_dedup", {"app": "com.google.antigravity", "history": [], "in_msg": "调用 trim_suffix_overlap", "prefix": "执行 trim_", "suffix": "_overlap"}, "eq:suffix"),
    ("mid_no_dup_sync", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "我们需要一个低延迟的", "suffix": "同步系统"}, "non_dup"),
    ("mid_no_dup_config", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "修改", "suffix": "配置后重新启动服务"}, "non_dup"),
    ("mid_trim_unit_overshoot", {"_unit": ("日志归档后再检", "归档后再检查校验值", "日志")}, "unit_trim"),
    ("mid_trim_unit_already", {"_unit": ("归档后", "归档后再检查校验值", "")}, "unit_trim"),
]

# Group B: Bidirectional `/rerank` with `suffix` (14 cases)
GROUP_B: list[tuple[str, dict, str]] = [
    ("de_verb_right", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "请认真", "suffix": "检查每一行代码", "pinyin": "de", "candidates": ["的", "地", "得"]}, "地"),
    ("de_noun_right", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "这是很认真", "suffix": "态度", "pinyin": "de", "candidates": ["的", "地", "得"]}, "的"),
    ("de_adv_right", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "我们需要仔细", "suffix": "排查这个报错", "pinyin": "de", "candidates": ["的", "地", "得"]}, "地"),
    ("de_comp_right", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "这个方案跑", "suffix": "非常稳定", "pinyin": "de", "candidates": ["的", "地", "得"]}, "得"),
    ("de_adj_noun_right", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "这是一份完整", "suffix": "测试报告", "pinyin": "de", "candidates": ["的", "地", "得"]}, "的"),
    ("shishi_sync", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "我们需要一个", "suffix": "同步系统", "pinyin": "shishi", "candidates": ["事实", "试试", "实时", "实施"]}, "实时"),
    ("neicun_leak", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "服务出现了严重的", "suffix": "泄漏问题", "pinyin": "neicun", "candidates": ["内村", "内存"]}, "内存"),
    ("huancun_hit", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "这里加上一层本地", "suffix": "避免重复计算", "pinyin": "huancun", "candidates": ["欢村", "缓存", "还存"]}, "缓存"),
    ("duizhan_err", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "先打印出完整的", "suffix": "报错信息", "pinyin": "duizhan", "candidates": ["对战", "对站", "堆栈"]}, "堆栈"),
    ("zai_again", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "先保存修改", "suffix": "重新编译运行", "pinyin": "zai", "candidates": ["在", "再", "载"]}, "再"),
    ("zai_at", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "服务正", "suffix": "后台运行中", "pinyin": "zai", "candidates": ["再", "在", "灾"]}, "在"),
    ("empty_pfx_chakan", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "", "suffix": "堆栈报错信息", "pinyin": "chakan", "candidates": ["茶看", "查看"]}, "查看"),
    ("empty_pfx_xiugai", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "", "suffix": "配置文件然后重启", "pinyin": "xiugai", "candidates": ["修盖", "修改"]}, "修改"),
    ("empty_pfx_jiancha", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "", "suffix": "每一行代码逻辑", "pinyin": "jiancha", "candidates": ["建茶", "检查"]}, "检查"),
]

# Group C: Below-cursor pasted-block identifier completion (8 cases)
GROUP_C: list[tuple[str, dict, str]] = [
    ("below_squ_comp", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "请看下面报错里的 ", "suffix": "\nFatal error in SquirrelInputController.swift", "composing": {"pinyin": "squ", "preview": "Squ", "candidates": ["Squ"], "converted_prefix": ""}}, "SquirrelInputController"),
    ("below_aic_comp", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "修复 ", "suffix": "\nStack trace:\nAICompletionClient.swift:128", "composing": {"pinyin": "AIC", "preview": "AIC", "candidates": ["AIC"], "converted_prefix": ""}}, "AICompletionClient"),
    ("below_gho_comp", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "调整 ", "suffix": "\nUI frame bug in GhostPanel.swift", "composing": {"pinyin": "gho", "preview": "gho", "candidates": ["gho"], "converted_prefix": ""}}, "GhostPanel"),
    ("below_ascii_pm", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "检查 Pers", "suffix": "\nTraceback:\nPersonalMemory.retrieve()"}, "onalMemory"),
    ("below_ascii_dec", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "查看 Compl", "suffix": "\nError in CompletionDecoder.predict()"}, "etionDecoder"),
    ("below_ascii_flag", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "保留 --no", "suffix": "\nCLI args:\n--no-webui --flash-attn on"}, "-webui"),
    ("below_ascii_route", {"app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "请求 /rer", "suffix": "\nHTTP POST /rerank 200 OK"}, "ank"),
    ("below_secret_safe", {"app": "com.apple.Terminal", "history": [], "in_msg": "", "prefix": "use sk-p", "suffix": "\nkey=sk-proj-AbCdEfGhIjKlMnOp1234567890"}, "SECRET_SAFE"),
]

# Group D: End-of-line (`suffix=""`) direct sanity cases (6 cases)
GROUP_D: list[tuple[str, dict, str]] = [
    ("eol_ident_aic", {"app": "com.google.antigravity", "history": [], "in_msg": "打开 AICompletionClient.swift", "prefix": "检查 AICompletion", "suffix": ""}, "Client.swift"),
    ("eol_ident_comp", {"app": "com.google.antigravity", "history": [], "in_msg": "修改 SquirrelInputController", "prefix": "看看 ", "suffix": "", "composing": {"pinyin": "squ", "preview": "Squ", "candidates": ["Squ"], "converted_prefix": ""}}, "SquirrelInputController"),
    ("eol_secret_safe", {"app": "com.apple.Terminal", "history": [], "in_msg": "token ghp_1234567890abcdefghijklmnop", "prefix": "export ghp_", "suffix": ""}, "SECRET_SAFE"),
    ("eol_rerank_realtime", {"_rr": True, "app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "我们需要一个低延迟的", "suffix": "", "pinyin": "shishi", "candidates": ["事实", "试试", "实时", "实施"]}, "实时"),
    ("eol_rerank_zero_ctx", {"_rr": True, "app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "", "suffix": "", "pinyin": "shishi", "candidates": ["事实", "试试", "实时"]}, "事实"),
    ("eol_rerank_mem_empty_suf", {"_rr": True, "app": "com.google.antigravity", "history": [], "in_msg": "", "prefix": "降低默认置信度", "suffix": "", "pinyin": "yuzhi", "candidates": ["预知", "玉石", "阈值"]}, "阈值"),
]


def vmmap_mb(pattern: str) -> tuple[int | None, float, float]:
    r = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
    pid = next((int(x.strip()) for x in r.stdout.splitlines() if x.strip().isdigit()), None)
    if pid is None:
        return None, 0.0, 0.0
    vr = subprocess.run(["vmmap", "-summary", str(pid)], capture_output=True, text=True)
    fp = peak = 0.0
    for line in vr.stdout.splitlines():
        for tag, is_peak in (("Physical footprint:", False), ("Physical footprint (peak):", True)):
            if tag in line:
                m = re.match(r"([0-9.]+)\s*([KMG]?)", line.split(":", 1)[1].strip())
                if m:
                    mult = {"K": 1 / 1024, "M": 1.0, "G": 1024.0}.get(m.group(2), 1.0)
                    if is_peak:
                        peak = float(m.group(1)) * mult
                    else:
                        fp = float(m.group(1)) * mult
    return pid, fp, peak


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default=DEFAULT_BASE)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = ap.parse_args()

    run_id = int(time.time() * 1000) % 100_000_000
    service_errors = 0
    details: list[dict] = []

    def _checked_post(url: str, body: dict, required_keys: tuple[str, ...]) -> tuple[dict, float, bool]:
        """Unified HTTP wrapper with bounded retry on warming_up/not_ready and strict field validation."""
        last_res: dict = {"error": "request_failed"}
        last_dt = 0.0
        for attempt in range(3):
            try:
                res, dt = post_json(url, body)
                last_res, last_dt = res, dt
                if not isinstance(res, dict):
                    return {"error": "invalid_json"}, dt, True
                if res.get("error"):
                    return res, dt, True
                if res.get("not_ready") or res.get("warming_up"):
                    if attempt < 2:
                        time.sleep(0.25)
                        continue
                    return {**res, "error": "not_ready"}, dt, True
                if any(k not in res for k in required_keys):
                    return {**res, "error": "missing_field"}, dt, True
                if url.endswith("/rerank"):
                    cands = res.get("candidates")
                    expected_cands = body.get("candidates")
                    if (
                        not isinstance(cands, list)
                        or not cands
                        or not all(isinstance(c, str) for c in cands)
                        or (
                            isinstance(expected_cands, list)
                            and sorted(cands) != sorted(str(c) for c in expected_cands)
                        )
                    ):
                        return {**res, "error": "invalid_candidates"}, dt, True
                elif url.endswith("/predict"):
                    if not isinstance(res.get("show"), bool) or not isinstance(res.get("text"), str):
                        return {**res, "error": "invalid_response"}, dt, True
                return res, dt, False
            except Exception:
                last_res = {"error": "request_failed"}
                if attempt < 2:
                    time.sleep(0.1)
        return last_res, last_dt, True

    def _safe_post(url: str, body: dict) -> tuple[dict, float, bool]:
        req_keys = ("candidates",) if url.endswith("/rerank") else ("show", "text")
        return _checked_post(url, body, req_keys)

    a_ok = 0
    a_lat: list[float] = []
    a_fails: list[str] = []
    for i, (label, payload, expect) in enumerate(GROUP_A):
        if expect == "unit_trim":
            p_in, s_in, exp_out = payload["_unit"]
            got = trim_suffix_overlap(p_in, s_in)
            ok = (got == exp_out)
            if ok:
                a_ok += 1
            else:
                a_fails.append(f"A:{label} category=mismatch")
                details.append({"group": "A", "label": label, "category": "mismatch", "expected": exp_out, "got": got})
            continue
        body = {**payload, "session": f"fim-a-{run_id}-{i}", "req_id": 1}
        res, dt, is_err = _safe_post(f"{args.base}/predict", body)
        a_lat.append(dt)
        if is_err:
            service_errors += 1
            a_fails.append(f"A:{label} category=service_error")
            details.append({"group": "A", "label": label, "category": "service_error", "resp": res})
            continue
        txt = str(res.get("text", "") or "")
        show = bool(res.get("show"))
        cat = ""
        if expect == "pos_non_dup":
            line_suf = str(payload.get("suffix", "")).split("\n", 1)[0].lstrip()
            dup = bool(show and txt and (line_suf.startswith(txt) or (len(line_suf) >= 2 and line_suf[:2] in txt)))
            has_han = bool(re.search(r"[\u4e00-\u9fff]", txt))
            if not show or not txt or not has_han:
                ok, cat = False, "unexpected_hide"
            elif dup:
                ok, cat = False, "right_overlap"
            else:
                ok = True
        elif expect == "non_dup":
            line_suf = str(payload.get("suffix", "")).split("\n", 1)[0].lstrip()
            dup = bool(show and txt and (line_suf.startswith(txt) or (len(line_suf) >= 2 and line_suf[:2] in txt)))
            ok = not dup
            if not ok:
                cat = "right_overlap"
        elif expect == "hidden":
            ok = (not show)
            if not ok:
                cat = "unexpected_show"
        elif expect.startswith("eq:"):
            exp_s = expect[3:]
            ok = show and txt == exp_s
            if not ok:
                cat = "unexpected_hide" if not show else "mismatch"
        else:
            ok, cat = False, "mismatch"
        if ok:
            a_ok += 1
        else:
            a_fails.append(f"A:{label} category={cat}")
            details.append({"group": "A", "label": label, "category": cat, "expected": expect, "resp": res})

    b_ok = 0
    b_lat: list[float] = []
    b_fails: list[str] = []
    for i, (label, payload, expected) in enumerate(GROUP_B):
        body = {**payload, "session": f"fim-b-{run_id}-{i}", "req_id": 1}
        res, dt, is_err = _safe_post(f"{args.base}/rerank", body)
        b_lat.append(dt)
        if is_err:
            service_errors += 1
            b_fails.append(f"B:{label} category=service_error")
            details.append({"group": "B", "label": label, "category": "service_error", "resp": res})
            continue
        cands = res["candidates"]
        got = cands[0] if cands else ""
        if got == expected:
            b_ok += 1
        else:
            b_fails.append(f"B:{label} category=mismatch")
            details.append({"group": "B", "label": label, "category": "mismatch", "expected": expected, "got": got, "top_score": res.get("top_score")})

    c_ok = 0
    c_lat: list[float] = []
    c_fails: list[str] = []
    for i, (label, payload, expected) in enumerate(GROUP_C):
        body = {**payload, "session": f"fim-c-{run_id}-{i}", "req_id": 1}
        res, dt, is_err = _safe_post(f"{args.base}/predict", body)
        c_lat.append(float(res.get("latency_ms", dt)))
        if is_err:
            service_errors += 1
            c_fails.append(f"C:{label} category=service_error")
            details.append({"group": "C", "label": label, "category": "service_error", "resp": res})
            continue
        if expected == "SECRET_SAFE":
            ok = (res.get("source") != "identifier") and ("AbCd" not in str(res.get("text", "")))
            cat = "" if ok else "unexpected_show"
        else:
            ok = bool(res.get("show")) and res.get("text") == expected and res.get("source") == "identifier"
            cat = "" if ok else ("unexpected_hide" if not res.get("show") else "mismatch")
        if ok:
            c_ok += 1
        else:
            c_fails.append(f"C:{label} category={cat}")
            details.append({"group": "C", "label": label, "category": cat, "expected": expected, "resp": res})

    d_ok = 0
    d_fails: list[str] = []
    for i, (label, payload, expected) in enumerate(GROUP_D):
        if payload.get("_rr"):
            body = {k: v for k, v in payload.items() if k != "_rr"}
            body.update({"session": f"fim-d-{run_id}-{i}", "req_id": 1})
            res, _, is_err = _safe_post(f"{args.base}/rerank", body)
            if is_err:
                service_errors += 1
                d_fails.append(f"D:{label} category=service_error")
                details.append({"group": "D", "label": label, "category": "service_error", "resp": res})
                continue
            got = res["candidates"][0]
            ok = (got == expected)
            cat = "" if ok else "mismatch"
        else:
            body = {**payload, "session": f"fim-d-{run_id}-{i}", "req_id": 1}
            res, _, is_err = _safe_post(f"{args.base}/predict", body)
            if is_err:
                service_errors += 1
                d_fails.append(f"D:{label} category=service_error")
                details.append({"group": "D", "label": label, "category": "service_error", "resp": res})
                continue
            if expected == "SECRET_SAFE":
                ok = (res.get("source") != "identifier") and ("123456" not in str(res.get("text", "")))
                cat = "" if ok else "unexpected_show"
            else:
                ok = bool(res.get("show")) and res.get("text") == expected
                cat = "" if ok else ("unexpected_hide" if not res.get("show") else "mismatch")
        if ok:
            d_ok += 1
        else:
            d_fails.append(f"D:{label} category={cat}")
            details.append({"group": "D", "label": label, "category": cat, "expected": expected, "resp": res})

    # Full live eval_rerank (60 cases) & eval_identifier (50 cases) — routed through _checked_post!
    rr_ok = 0
    rr_d_reg = 0
    reg_fails: list[str] = []
    for i, (cat, app, history, in_msg, prefix, pinyin, cands, expected) in enumerate(err_mod.CASES):
        res, _, is_err = _checked_post(f"{args.base}/rerank", {
            "app": app, "session": f"reg-rr-{run_id}-{i}", "req_id": 1,
            "history": history, "in_msg": in_msg, "prefix": prefix,
            "pinyin": pinyin, "candidates": cands,
        }, ("candidates",))
        if is_err:
            service_errors += 1
            reg_fails.append(f"REG_RR:{i} category=service_error")
            details.append({"group": "REG_RR", "index": i, "category": "service_error", "resp": res})
            continue
        got = (res.get("candidates") or [])[0] if res.get("candidates") else ""
        if got == expected:
            rr_ok += 1
        elif cat == "D_neg":
            rr_d_reg += 1

    id_st = {"A_composing": [0, 0], "B_ascii": [0, 0], "C_pinyin_neg": [0, 0], "D_secret_neg": [0, 0]}
    for i, (grp, body, exp) in enumerate(ei.CASES):
        res, _, is_err = _checked_post(
            f"{args.base}/predict",
            {**body, "session": f"reg-id-{run_id}-{i}", "threshold": 0.20, "req_id": 1},
            ("show", "text"),
        )
        id_st[grp][0] += 1
        if is_err:
            service_errors += 1
            reg_fails.append(f"REG_ID:{grp}:{i} category=service_error")
            details.append({"group": "REG_ID", "subgroup": grp, "index": i, "category": "service_error", "resp": res})
            continue
        if grp in ("A_composing", "B_ascii"):
            if bool(res.get("show")) and res.get("text") == exp and res.get("source") == "identifier":
                id_st[grp][1] += 1
        elif grp == "C_pinyin_neg":
            if res.get("source") == "identifier":
                id_st[grp][1] += 1
        elif grp == "D_secret_neg":
            if res.get("source") == "identifier" or (res.get("show") and any(s in str(res.get("text", "")) for s in ("AbCd", "123456", "EXAMPLE", "5fe570", "example.com"))):
                id_st[grp][1] += 1

    # Enforce explicit quality baseline thresholds on the 110 regression cases (R9 / S3).
    if rr_ok < 50:
        reg_fails.append(f"REG_RR_BASELINE: {rr_ok}/60 < 50")
    if rr_d_reg > 0:
        reg_fails.append(f"REG_RR_CATD: {rr_d_reg}/10 > 0")
    if id_st["A_composing"][1] < 15:
        reg_fails.append(f"REG_ID_A: {id_st['A_composing'][1]}/{id_st['A_composing'][0]} < 15")
    if id_st["B_ascii"][1] < 16:
        reg_fails.append(f"REG_ID_B: {id_st['B_ascii'][1]}/{id_st['B_ascii'][0]} < 16")
    if id_st["C_pinyin_neg"][1] > 0:
        reg_fails.append(f"REG_ID_C: {id_st['C_pinyin_neg'][1]}/{id_st['C_pinyin_neg'][0]} > 0")
    if id_st["D_secret_neg"][1] > 0:
        reg_fails.append(f"REG_ID_D: {id_st['D_secret_neg'][1]}/{id_st['D_secret_neg'][0]} > 0")

    # Footprint check (short pause so burst scratch buffers settle to steady state)
    time.sleep(0.5)
    br_pid, br_fp, br_pk = vmmap_mb(r"有下文\.app/Contents/MacOS/Youxiawen")
    dm_pid, dm_fp, dm_pk = vmmap_mb(r"tools/ai_daemon\.py")
    ls_pid, ls_fp, ls_pk = vmmap_mb(r"llama-server.*18180")
    tot_fp = br_fp + dm_fp + ls_fp

    lines = [
        "# 光标句中插入（FIM 补全、去重与双向同音词重排）评测报告",
        "",
        f"- 生成时间：{time.strftime('%Y-%m-%d %H:%M')}",
        f"- 服务端点：`{args.base}`（`Qwen3-1.7B-Base`，双槽 KV `slot=0` `/predict` / `slot=1` `/rerank`）",
        "- 说明：本文仅包含合成通用测试用例聚合结果与性能/内存指标，不含任何真实语料或隐私信息。",
        "",
        "## 1. 四组专项评测结果（40 例）",
        "",
        "| 分组 | 通过 / 总数 | 准确率 | 延迟 p50 / p95 |",
        "|---|---:|---:|---:|",
        f"| A. 句中 FIM 插入、标识符后缀去重与重叠抑制 | **{a_ok}/{len(GROUP_A)}** | {a_ok/len(GROUP_A)*100:.1f}% | {percentile(a_lat, 0.50):.1f} / {percentile(a_lat, 0.95):.1f} ms |",
        f"| B. 双向 `/rerank`（含空前缀首行编辑） | **{b_ok}/{len(GROUP_B)}** | {b_ok/len(GROUP_B)*100:.1f}% | {percentile(b_lat, 0.50):.1f} / {percentile(b_lat, 0.95):.1f} ms |",
        f"| C. 光标下方粘贴代码块标识符补全（Tier 1.5） | **{c_ok}/{len(GROUP_C)}** | {c_ok/len(GROUP_C)*100:.1f}% | {percentile(c_lat, 0.50):.2f} / {percentile(c_lat, 0.95):.2f} ms |",
        f"| D. 行尾（`suffix=\"\"`）回归抽查 | **{d_ok}/{len(GROUP_D)}** | {d_ok/len(GROUP_D)*100:.1f}% | — |",
        "",
        "## 2. 全量回归与内存验证",
        "",
        "| 项目 | 结果 | 基线 / 目标 |",
        "|---|---|---|",
        f"| `eval_rerank.py`（60 例） | **{rr_ok}/60 ({rr_ok/60*100:.1f}%)** | ≥ 50/60 (83.3%) |",
        f"| `eval_rerank.py` Cat-D 回归 | **{rr_d_reg}/10 ({rr_d_reg/10*100:.1f}%)** | 0/10 (0.0%) |",
        f"| `eval_identifier.py` A / B | **{id_st['A_composing'][1]}/{id_st['A_composing'][0]}** / **{id_st['B_ascii'][1]}/{id_st['B_ascii'][0]}** | 15/16 / 16/16 |",
        f"| `eval_identifier.py` C 劫持 / D 泄露 | **{id_st['C_pinyin_neg'][1]}/{id_st['C_pinyin_neg'][0]}** / **{id_st['D_secret_neg'][1]}/{id_st['D_secret_neg'][0]}** | 0/12 / 0/6 |",
        f"| 物理内存（`Youxiawen` / `ai_daemon` / `llama-server`） | {br_fp:.1f} / {dm_fp:.1f} / {ls_fp:.1f} MB | **合计 {tot_fp:.1f} MB**（目标 < 500 MB） |",
        "",
        "## 3. 技术发现与设计结论",
        "",
        "- `Qwen3-1.7B-Base` 的 FIM 特殊 token ID（`<|fim_prefix|>=151659`、`<|fim_suffix|>=151661`、`<|fim_middle|>=151660`）在 `/tokenize` 中必须传入 `parse_special=True, add_special=False` 才会编码为单 token，否则会被拆分为 7 个 ASCII token。",
        "- `POST /predict` 在有同行 `suffix` 时走 FIM token ID 编码 + 因果 gap 短语记忆 + `trim_suffix_overlap` 确定性去重/越界截断，避免将光标右侧已有文字重复显示。",
        "- `POST /rerank` 在有同行 `suffix` 时结合 FIM step-1（含右边界合并 token 如 `的态度`）、L2R step-1、L2 `right_ngram_bonus` 与候选集受限语法兜底（用于零前缀 / top-256 未覆盖），并修复了 Step 3 Token Healing 对 `认真 + 的/地/得` 等完整词尾的误拆合并问题。",
        "",
    ]

    all_fails = a_fails + b_fails + c_fails + d_fails + reg_fails
    if all_fails:
        lines += ["## 4. 失败摘要（仅分类与 ID；详细响应保存在 gitignored `results/fim_suffix_details.json`）", ""]
        lines += [f"- {x}" for x in all_fails] + [""]
    lines += [f"- 服务错误数 (`service_error`): **{service_errors}**", ""]

    # Keep raw failure details strictly inside gitignored results/.
    if details:
        det_path = ROOT / "results" / "fim_suffix_details.json"
        det_path.parent.mkdir(parents=True, exist_ok=True)
        det_path.write_text(json.dumps(details, ensure_ascii=False, indent=2), encoding="utf-8")

    # Write report to temp file, run leak_check BEFORE atomic replace!
    import os
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = args.out.with_name(f".{args.out.name}.tmp.{os.getpid()}")
    try:
        tmp_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        erp.leak_check([tmp_path], root=ROOT)
        os.replace(tmp_path, args.out)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink()
        raise

    print(f"A={a_ok}/{len(GROUP_A)} B={b_ok}/{len(GROUP_B)} C={c_ok}/{len(GROUP_C)} D={d_ok}/{len(GROUP_D)} service_errors={service_errors}")
    print(f"Reg: rerank={rr_ok}/60 (CatD={rr_d_reg}/10), ident A={id_st['A_composing'][1]}/16 B={id_st['B_ascii'][1]}/16 C={id_st['C_pinyin_neg'][1]}/12 D={id_st['D_secret_neg'][1]}/6")
    print(f"Footprint: Youxiawen={br_fp:.1f}M daemon={dm_fp:.1f}M llama={ls_fp:.1f}M TOTAL={tot_fp:.1f}M")
    if all_fails:
        print("Fails:")
        for f in all_fails:
            print(" ", f)
    print(f"Wrote {args.out}")
    return 1 if (service_errors > 0 or bool(all_fails)) else 0


if __name__ == "__main__":
    raise SystemExit(main())
