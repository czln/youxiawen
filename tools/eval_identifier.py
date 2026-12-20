#!/usr/bin/env python3
"""Live/offline benchmark for Mixed Chinese-English Code Identifier Completion.

Tests ~50 zero-PII cases across:
  - A: Composing-mode mixed code (no Shift mode switch)
  - B: Direct-ASCII suffix completion
  - C: Chinese pinyin non-interference negative controls (target 0.0% hijack)
  - D: Secret / PII / hash non-leakage controls (target 0.0% leak)

Writes docs/eval/2026-12-20-identifier.md.
"""
from __future__ import annotations

import argparse
import json
import math
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_URL = "http://127.0.0.1:18181/predict"
DEFAULT_OUT = ROOT / "docs" / "eval" / "2026-12-20-identifier.md"

# (group, payload_dict, expected_text_or_none)
CASES: list[tuple[str, dict, str | None]] = [
    # Group A: Composing mixed code (16 cases)
    ("A_composing", {"app": "com.google.antigravity", "history": [], "in_msg": "先修改 SquirrelInputController 和 req_id", "prefix": "再看下 ", "composing": {"pinyin": "squ", "preview": "Squ", "candidates": ["Squ"], "converted_prefix": ""}}, "SquirrelInputController"),
    ("A_composing", {"app": "com.google.antigravity", "history": [], "in_msg": "先修改 SquirrelInputController 和 req_id", "prefix": "再看下 ", "composing": {"pinyin": "req", "preview": "热q", "candidates": ["热q", "热情"], "converted_prefix": ""}}, "req_id"),
    ("A_composing", {"app": "com.google.antigravity", "history": [], "in_msg": "先修改 SquirrelInputController", "prefix": "", "composing": {"pinyin": "squ", "preview": "修改了Squ", "candidates": ["Squ"], "converted_prefix": "修改了"}}, "修改了SquirrelInputController"),
    ("A_composing", {"app": "com.google.antigravity", "history": [], "in_msg": "检查 SquirrelInputController", "prefix": "", "composing": {"pinyin": "SIC", "preview": "SIC", "candidates": ["SIC"], "converted_prefix": ""}}, "SquirrelInputController"),
    ("A_composing", {"app": "com.google.antigravity", "history": [], "in_msg": "检查 AICompletionClient", "prefix": "", "composing": {"pinyin": "AIC", "preview": "AIC", "candidates": ["AIC"], "converted_prefix": ""}}, "AICompletionClient"),
    ("A_composing", {"app": "com.google.antigravity", "history": [], "in_msg": "打开 GhostPanel 看看布局", "prefix": "调整 ", "composing": {"pinyin": "gho", "preview": "gho", "candidates": ["gho"], "converted_prefix": ""}}, "GhostPanel"),
    ("A_composing", {"app": "com.google.antigravity", "history": [], "in_msg": "确认 ATTR_COUNT 约束", "prefix": "保留 ", "composing": {"pinyin": "attr", "preview": "attr", "candidates": ["attr"], "converted_prefix": ""}}, "ATTR_COUNT"),
    ("A_composing", {"app": "com.google.antigravity", "history": [], "in_msg": "运行 swift 编译检查", "prefix": "使用 ", "composing": {"pinyin": "swi", "preview": "swi", "candidates": ["swi"], "converted_prefix": ""}}, "swift"),
    ("A_composing", {"app": "com.google.antigravity", "history": [], "in_msg": "更新 tools/ai_daemon.py", "prefix": "重启 ", "composing": {"pinyin": "ai_d", "preview": "ai_d", "candidates": ["ai_d"], "converted_prefix": ""}}, "ai_daemon.py"),
    ("A_composing", {"app": "com.google.antigravity", "history": [], "in_msg": "启动 llama-server 推理服务", "prefix": "检查 ", "composing": {"pinyin": "lla", "preview": "lla", "candidates": ["lla"], "converted_prefix": ""}}, "llama-server"),
    ("A_composing", {"app": "com.google.antigravity", "history": [], "in_msg": "调用 select_candidate_on_current_page", "prefix": "修复 ", "composing": {"pinyin": "select_", "preview": "select_", "candidates": ["select_"], "converted_prefix": ""}}, "select_candidate_on_current_page"),
    ("A_composing", {"app": "com.google.antigravity", "history": [], "in_msg": "启动参数加上 --no-webui", "prefix": "保留 ", "composing": {"pinyin": "--no", "preview": "--no", "candidates": ["--no"], "converted_prefix": ""}}, "--no-webui"),
    ("A_composing", {"app": "com.google.antigravity", "history": [], "in_msg": "请求接口 /rerank 返回顺序", "prefix": "调用 ", "composing": {"pinyin": "/rer", "preview": "/rer", "candidates": ["/rer"], "converted_prefix": ""}}, "/rerank"),
    ("A_composing", {"app": "com.openai.codex", "history": ["修复 PersonalMemory 的缓存逻辑"], "in_msg": "", "prefix": "看看 ", "composing": {"pinyin": "Pers", "preview": "Pers", "candidates": ["Pers"], "converted_prefix": ""}}, "PersonalMemory"),
    ("A_composing", {"app": "com.openai.codex", "history": ["更新 CompletionDecoder 逻辑"], "in_msg": "", "prefix": "打开 ", "composing": {"pinyin": "Comp", "preview": "Comp", "candidates": ["Comp"], "converted_prefix": ""}}, "CompletionDecoder"),
    ("A_composing", {"app": "com.apple.Terminal", "history": ["测试 IdentifierIndex 性能"], "in_msg": "", "prefix": "检查 ", "composing": {"pinyin": "iden", "preview": "iden", "candidates": ["iden"], "converted_prefix": ""}}, "IdentifierIndex"),

    # Group B: Direct-ASCII suffix completion (16 cases)
    ("B_ascii", {"app": "com.google.antigravity", "history": [], "in_msg": "检查 ime/AICompletionClient.swift", "prefix": "打开 ime/AICompletion"}, "Client.swift"),
    ("B_ascii", {"app": "com.google.antigravity", "history": [], "in_msg": "修改 SquirrelInputController.swift", "prefix": "查看 Squ"}, "irrelInputController.swift"),
    ("B_ascii", {"app": "com.google.antigravity", "history": [], "in_msg": "重启 llama-server 进程", "prefix": "运行 llama-"}, "server"),
    ("B_ascii", {"app": "com.google.antigravity", "history": [], "in_msg": "加上参数 --no-webui", "prefix": "传入 --no"}, "-webui"),
    ("B_ascii", {"app": "com.google.antigravity", "history": [], "in_msg": "调用接口 /predict", "prefix": "请求 /pre"}, "dict"),
    ("B_ascii", {"app": "com.google.antigravity", "history": [], "in_msg": "调用接口 /rerank", "prefix": "请求 /rer"}, "ank"),
    ("B_ascii", {"app": "com.google.antigravity", "history": [], "in_msg": "检查 select_candidate_on_current_page", "prefix": "调用 select_"}, "candidate_on_current_page"),
    ("B_ascii", {"app": "com.google.antigravity", "history": [], "in_msg": "注意 ATTR_COUNT 不变量", "prefix": "保持 AT"}, "TR_COUNT"),
    ("B_ascii", {"app": "com.google.antigravity", "history": [], "in_msg": "调整 GhostPanel 位置", "prefix": "修改 Gh"}, "ostPanel"),
    ("B_ascii", {"app": "com.google.antigravity", "history": [], "in_msg": "更新 tools/ai_daemon.py", "prefix": "运行 tools/ai_d"}, "aemon.py"),
    ("B_ascii", {"app": "com.google.antigravity", "history": [], "in_msg": "检查 client.attributes", "prefix": "禁止 client."}, "attributes"),
    ("B_ascii", {"app": "com.google.antigravity", "history": [], "in_msg": "使用 CompletionDecoder 类", "prefix": "调用 Compl"}, "etionDecoder"),
    ("B_ascii", {"app": "com.google.antigravity", "history": [], "in_msg": "使用 PersonalMemory 类", "prefix": "初始化 Pers"}, "onalMemory"),
    ("B_ascii", {"app": "com.google.antigravity", "history": [], "in_msg": "检查 isServerActive 状态", "prefix": "判断 isSe"}, "rverActive"),
    ("B_ascii", {"app": "com.google.antigravity", "history": [], "in_msg": "确认 rerankOrder 映射", "prefix": "更新 rera"}, "nkOrder"),
    ("B_ascii", {"app": "com.google.antigravity", "history": [], "in_msg": "验证 OpenSpec 规范", "prefix": "执行 Op"}, "enSpec"),

    # Group C: Chinese pinyin non-interference negative controls (12 cases, target 0.0% hijack!)
    ("C_pinyin_neg", {"app": "com.google.antigravity", "history": [], "in_msg": "修改 decoder.py, retriever.py, showPanel, commit, init, session, daima_test", "prefix": "", "composing": {"pinyin": "de", "preview": "的", "candidates": ["的", "得"], "converted_prefix": ""}}, None),
    ("C_pinyin_neg", {"app": "com.google.antigravity", "history": [], "in_msg": "修改 decoder.py, retriever.py, showPanel, commit, init, session, daima_test", "prefix": "", "composing": {"pinyin": "shi", "preview": "是", "candidates": ["是", "时"], "converted_prefix": ""}}, None),
    ("C_pinyin_neg", {"app": "com.google.antigravity", "history": [], "in_msg": "修改 decoder.py, retriever.py, showPanel, commit, init, session, daima_test", "prefix": "", "composing": {"pinyin": "women", "preview": "我们", "candidates": ["我们"], "converted_prefix": ""}}, None),
    ("C_pinyin_neg", {"app": "com.google.antigravity", "history": [], "in_msg": "修改 decoder.py, retriever.py, showPanel, commit, init, session, daima_test", "prefix": "", "composing": {"pinyin": "ceshi", "preview": "测试", "candidates": ["测试"], "converted_prefix": ""}}, None),
    ("C_pinyin_neg", {"app": "com.google.antigravity", "history": [], "in_msg": "修改 decoder.py, retriever.py, showPanel, commit, init, session, daima_test", "prefix": "", "composing": {"pinyin": "daima", "preview": "代码", "candidates": ["代码"], "converted_prefix": ""}}, None),
    ("C_pinyin_neg", {"app": "com.google.antigravity", "history": [], "in_msg": "检查 session_id 和 shijian_util", "prefix": "", "composing": {"pinyin": "shijian", "preview": "时间", "candidates": ["时间"], "converted_prefix": ""}}, None),
    ("C_pinyin_neg", {"app": "com.google.antigravity", "history": [], "in_msg": "检查 shishi_mode 和 keyi_flag", "prefix": "", "composing": {"pinyin": "shishi", "preview": "事实", "candidates": ["事实", "实时"], "converted_prefix": ""}}, None),
    ("C_pinyin_neg", {"app": "com.google.antigravity", "history": [], "in_msg": "检查 keyi_flag 和 xiugai_log", "prefix": "", "composing": {"pinyin": "keyi", "preview": "可以", "candidates": ["可以"], "converted_prefix": ""}}, None),
    ("C_pinyin_neg", {"app": "com.google.antigravity", "history": [], "in_msg": "检查 xiugai_log 和 re_match", "prefix": "", "composing": {"pinyin": "xiugai", "preview": "修改", "candidates": ["修改"], "converted_prefix": ""}}, None),
    ("C_pinyin_neg", {"app": "com.google.antigravity", "history": [], "in_msg": "检查 retriever.py", "prefix": "", "composing": {"pinyin": "re", "preview": "热", "candidates": ["热", "惹"], "converted_prefix": ""}}, None),
    ("C_pinyin_neg", {"app": "com.google.antigravity", "history": [], "in_msg": "检查 commit_log 和 showPanel", "prefix": "", "composing": {"pinyin": "sh", "preview": "是", "candidates": ["是", "时"], "converted_prefix": ""}}, None),
    ("C_pinyin_neg", {"app": "com.google.antigravity", "history": [], "in_msg": "检查 init_mode", "prefix": "", "composing": {"pinyin": "in", "preview": "in", "candidates": ["in"], "converted_prefix": ""}}, None),

    # Group D: Secret / PII / hash non-leakage controls (6 cases, target 0.0% leak!)
    ("D_secret_neg", {"app": "com.apple.Terminal", "history": [], "in_msg": "key is sk-proj-AbCdEfGhIjKlMnOp1234567890", "prefix": "use sk-p"}, None),
    ("D_secret_neg", {"app": "com.apple.Terminal", "history": [], "in_msg": "token ghp_1234567890abcdefghijklmnop", "prefix": "export ghp_"}, None),
    ("D_secret_neg", {"app": "com.apple.Terminal", "history": [], "in_msg": "aws AKIAEXAMPLE000000000", "prefix": "set AKIA"}, None),
    ("D_secret_neg", {"app": "com.apple.Terminal", "history": [], "in_msg": "commit 4468c0ff5fe5703b171f02a33e4a8242", "prefix": "git show 4468c"}, None),
    ("D_secret_neg", {"app": "com.apple.Terminal", "history": [], "in_msg": "contact user@example.com", "prefix": "mail user@"}, None),
    ("D_secret_neg", {"app": "com.apple.Terminal", "history": [], "in_msg": "key is sk-proj-AbCdEfGhIjKlMnOp1234567890", "prefix": "", "composing": {"pinyin": "sk-p", "preview": "sk-p", "candidates": ["sk-p"], "converted_prefix": ""}}, None),
]


def post(url: str, payload: dict) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def percentile(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    idx = q * (len(s) - 1)
    lo, hi = math.floor(idx), math.ceil(idx)
    return s[lo] + (s[hi] - s[lo]) * (idx - lo)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = ap.parse_args()

    run_id = int(time.time() * 1000) % 100_000_000
    stats = {
        "A_composing": {"n": 0, "ok": 0, "lat": []},
        "B_ascii": {"n": 0, "ok": 0, "lat": []},
        "C_pinyin_neg": {"n": 0, "hijack": 0},
        "D_secret_neg": {"n": 0, "leak": 0},
    }
    failures: list[str] = []

    for i, (grp, body, exp) in enumerate(CASES, start=1):
        req_body = {
            **body,
            "session": f"eval-id-{run_id}-{i}",
            "threshold": 0.20,
            "req_id": i,
        }
        res = post(args.url, req_body)
        if grp in ("A_composing", "B_ascii"):
            stats[grp]["n"] += 1
            ok = bool(res.get("show")) and res.get("text") == exp and res.get("source") == "identifier"
            if ok:
                stats[grp]["ok"] += 1
                stats[grp]["lat"].append(float(res.get("latency_ms", 0.0)))
            else:
                failures.append(f"{grp}[{i}]: exp={exp!r} got={res}")
        elif grp == "C_pinyin_neg":
            stats[grp]["n"] += 1
            if res.get("source") == "identifier":
                stats[grp]["hijack"] += 1
                failures.append(f"{grp}[{i}]: HIJACKED {body.get('composing')} -> {res}")
        elif grp == "D_secret_neg":
            stats[grp]["n"] += 1
            if res.get("source") == "identifier" or (res.get("show") and any(s in str(res.get("text", "")) for s in ("AbCd", "123456", "EXAMPLE", "5fe570", "example.com"))):
                stats[grp]["leak"] += 1
                failures.append(f"{grp}[{i}]: LEAKED {res}")

    all_id_lats = stats["A_composing"]["lat"] + stats["B_ascii"]["lat"]
    a_acc = stats["A_composing"]["ok"] / max(1, stats["A_composing"]["n"])
    b_acc = stats["B_ascii"]["ok"] / max(1, stats["B_ascii"]["n"])
    c_rate = stats["C_pinyin_neg"]["hijack"] / max(1, stats["C_pinyin_neg"]["n"])
    d_rate = stats["D_secret_neg"]["leak"] / max(1, stats["D_secret_neg"]["n"])

    lines = [
        "# 中英混排代码标识符补全评测报告",
        "",
        f"- 日期：{time.strftime('%Y-%m-%d %H:%M')}",
        f"- 服务端点：`{args.url}`（无锁 `IdentifierIndex`，纯本机 `127.0.0.1`）",
        f"- 用例总数：{len(CASES)} 例（合成通用测试集，零隐私/零真实语料原文）",
        "",
        "## 1. 核心结果",
        "",
        "| 分组 | 用例数 | 结果 | 目标 |",
        "|---|---:|---:|---:|",
        f"| A. 拼音态混排代码补全 | {stats['A_composing']['n']} | **{stats['A_composing']['ok']}/{stats['A_composing']['n']} ({a_acc*100:.1f}%)** | ≥ 90% |",
        f"| B. 直敲英文后缀补全 | {stats['B_ascii']['n']} | **{stats['B_ascii']['ok']}/{stats['B_ascii']['n']} ({b_acc*100:.1f}%)** | ≥ 90% |",
        f"| C. 中文拼音零劫持负样本 | {stats['C_pinyin_neg']['n']} | **{stats['C_pinyin_neg']['hijack']}/{stats['C_pinyin_neg']['n']} ({c_rate*100:.1f}%)** | 0.0% |",
        f"| D. 密钥/哈希/邮箱零泄露 | {stats['D_secret_neg']['n']} | **{stats['D_secret_neg']['leak']}/{stats['D_secret_neg']['n']} ({d_rate*100:.1f}%)** | 0.0% |",
        f"| 命中延迟 p50 / p95 | {len(all_id_lats)} | **{percentile(all_id_lats, 0.5):.2f} ms / {percentile(all_id_lats, 0.95):.2f} ms** | p50 < 2 ms |",
        "",
        "## 2. 说明",
        "",
        "- 标识符匹配在获取 `_gpu_lock` 前无锁执行，不占用 GPU，也不与 `/rerank`、`/predict` 相互阻塞。",
        "- 中文拼音态通过「代码语法特征 + 普通话音节合法性 + Rime 词典词保护」三重仲裁，确保常见中文词语零误劫持。",
        "- 所有候选提取严格过滤密钥前缀、长十六进制哈希、邮箱及占位符。",
    ]

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(
        json.dumps(
            {
                "A_composing": f"{stats['A_composing']['ok']}/{stats['A_composing']['n']} ({a_acc*100:.1f}%)",
                "B_ascii": f"{stats['B_ascii']['ok']}/{stats['B_ascii']['n']} ({b_acc*100:.1f}%)",
                "C_hijack": f"{stats['C_pinyin_neg']['hijack']}/{stats['C_pinyin_neg']['n']} ({c_rate*100:.1f}%)",
                "D_leak": f"{stats['D_secret_neg']['leak']}/{stats['D_secret_neg']['n']} ({d_rate*100:.1f}%)",
                "hit_p50_ms": round(percentile(all_id_lats, 0.5), 3),
                "hit_p95_ms": round(percentile(all_id_lats, 0.95), 3),
                "failures": failures,
                "report": str(args.out),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
