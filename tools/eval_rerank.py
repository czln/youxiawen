#!/usr/bin/env python3
"""Offline/live benchmark for Item 4 context-aware LLM + L2 homophone reranking (`POST /rerank`).

Sends ~60 curated, zero-PII Chinese homophone cases across 5 categories to the live
local daemon at http://127.0.0.1:18181/rerank and writes docs/eval/2026-12-20-rerank.md.
"""
from __future__ import annotations

import argparse
import json
import math
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_URL = "http://127.0.0.1:18181/rerank"
DEFAULT_OUT = ROOT / "docs" / "eval" / "2026-12-20-rerank.md"

# Each tuple: (cat, app, history, in_msg, prefix, pinyin, candidates, expected)
CASES: list[tuple[str, str, list[str], str, str, str, list[str], str]] = [
    # (A) Tech / engineering homophones (24 cases)
    ("A_tech", "com.google.antigravity", [], "", "先看看这里报错的", "duizhan", ["对战", "对站", "堆栈", "队战", "对"], "堆栈"),
    ("A_tech", "com.google.antigravity", [], "", "我们需要一个低延迟的", "shishi", ["事实", "试试", "实时", "实施"], "实时"),
    ("A_tech", "com.google.antigravity", [], "", "先完成本地打包再进行", "bushu", ["部属", "不输", "部署", "补数"], "部署"),
    ("A_tech", "com.google.antigravity", [], "", "接口请求前需要做好", "jianquan", ["健全", "鉴权", "见全"], "鉴权"),
    ("A_tech", "com.google.antigravity", [], "", "异步请求结束后会触发", "huidiao", ["毁掉", "回调", "会掉"], "回调"),
    ("A_tech", "com.google.antigravity", [], "", "服务运行一段时间后出现", "neicun", ["内村", "内存"], "内存"),
    ("A_tech", "com.google.antigravity", [], "", "本地加载模型时需要读取", "quanzhong", ["全中", "权重", "劝种"], "权重"),
    ("A_tech", "com.google.antigravity", [], "", "千万不要在主", "xiancheng", ["现成", "县城", "线程", "限程"], "线程"),
    ("A_tech", "com.google.antigravity", [], "", "为了避免重复计算加上一层", "huancun", ["欢村", "缓存", "还存"], "缓存"),
    ("A_tech", "com.google.antigravity", [], "", "降低默认置信度", "yuzhi", ["预知", "玉石", "阈值", "育智"], "阈值"),
    ("A_tech", "com.google.antigravity", [], "", "留出集用于防止模型效果", "tuihua", ["推话", "退化", "腿化"], "退化"),
    ("A_tech", "com.google.antigravity", [], "", "不要在热路径上同步", "diaoyong", ["掉用", "调用", "雕用"], "调用"),
    ("A_tech", "com.google.antigravity", [], "", "多个任务之间可以", "bingxing", ["病行", "并行", "冰行"], "并行"),
    ("A_tech", "com.google.antigravity", [], "", "这段逻辑太乱了需要", "chongxie", ["虫写", "重写", "冲写"], "重写"),
    ("A_tech", "com.openai.codex", [], "", "提交代码前先跑一遍", "danyuan", ["但愿", "单元", "单源"], "单元"),
    ("A_tech", "com.openai.codex", [], "", "请检查这个函数的返回值", "leixing", ["雷星", "类型", "泪型"], "类型"),
    ("A_tech", "com.openai.codex", [], "", "如果网络超时需要自动", "chongshi", ["充实", "重拾", "重试"], "重试"),
    ("A_tech", "com.apple.Terminal", [], "", "修改配置后需要重新加载", "jincheng", ["今城", "进程", "近程"], "进程"),
    ("A_tech", "com.google.antigravity", [], "", "数据库查询太慢可以加个", "suoyin", ["所引", "索引", "缩印"], "索引"),
    ("A_tech", "com.google.antigravity", [], "", "客户端和服务端通过本地", "duankou", ["端扣", "端口", "短口"], "端口"),
    ("A_tech", "com.google.antigravity", [], "", "排查问题时要先查看系统", "rizhi", ["日之", "励志", "日志"], "日志"),
    ("A_tech", "com.google.antigravity", [], "", "输入法界面显示一个灰色", "houxuan", ["后选", "候选", "厚选"], "候选"),
    ("A_tech", "com.google.antigravity", [], "", "先把所有敏感信息在内存里", "tuomin", ["脱敏", "托敏", "拖敏"], "脱敏"),
    ("A_tech", "com.google.antigravity", [], "", "这个模块依赖外部动态", "lianjie", ["连结", "廉洁", "链接"], "链接"),

    # (B) Grammar / function words (10 cases)
    ("B_grammar", "com.google.antigravity", [], "", "先跑测试然后", "zai", ["在", "再", "载"], "再"),
    ("B_grammar", "com.google.antigravity", [], "", "现在服务正", "zai", ["再", "在", "灾"], "在"),
    ("B_grammar", "com.google.antigravity", [], "", "需要仔细", "de", ["的", "地", "得"], "地"),
    ("B_grammar", "com.google.antigravity", [], "", "这个方案跑", "de", ["的", "地", "得"], "得"),
    ("B_grammar", "com.google.antigravity", [], "", "这是一种常用", "de", ["地", "得", "的"], "的"),
    ("B_grammar", "com.google.antigravity", [], "", "这个改动好", "xiang", ["象", "像", "向"], "像"),
    ("B_grammar", "com.google.antigravity", [], "", "我们需要", "zuo", ["作", "做", "座"], "做"),
    ("B_grammar", "com.google.antigravity", [], "", "这只是作为一项", "zuo", ["做", "作", "座"], "作"),
    ("B_grammar", "com.google.antigravity", [], "", "你先", "ba", ["吧", "把", "八"], "把"),
    ("B_grammar", "com.google.antigravity", [], "", "那我们就先这样", "ba", ["把", "吧", "八"], "吧"),

    # (C) Split-char boundary healed homophones (10 cases)
    ("C_heal", "com.google.antigravity", [], "", "程序已暂停，请读取报错堆", "zhan", ["站", "战", "占", "栈"], "栈"),
    ("C_heal", "com.google.antigravity", [], "", "千万不要阻塞主线", "cheng", ["成", "城", "承", "程"], "程"),
    ("C_heal", "com.google.antigravity", [], "", "每次重启都会清空本地缓", "cun", ["村", "寸", "存"], "存"),
    ("C_heal", "com.google.antigravity", [], "", "打包完成后需要重新部", "shu", ["数", "书", "树", "署"], "署"),
    ("C_heal", "com.google.antigravity", [], "", "请帮我检查这个模块的鉴", "quan", ["全", "劝", "权"], "权"),
    ("C_heal", "com.google.antigravity", [], "", "降低模型打分阈", "zhi", ["只", "之", "知", "值"], "值"),
    ("C_heal", "com.google.antigravity", [], "", "运行一段时间后出现内", "cun", ["村", "寸", "存"], "存"),
    ("C_heal", "com.google.antigravity", [], "", "输入法界面显示在当前光", "biao", ["表", "飙", "标"], "标"),
    ("C_heal", "com.google.antigravity", [], "", "请先阅读本地配", "zhi", ["只", "之", "置"], "置"),
    ("C_heal", "com.google.antigravity", [], "", "这里要避免重复调", "yong", ["永", "勇", "用"], "用"),

    # (D) Muscle-memory negative controls (10 cases — target 0.0% regression!)
    ("D_neg", "com.google.antigravity", [], "", "", "shishi", ["事实", "试试", "实时"], "事实"),
    ("D_neg", "com.openai.codex", [], "", "", "shishi", ["试试", "事实", "实时"], "试试"),
    ("D_neg", "com.google.antigravity", [], "", "", "shi", ["是", "时", "十"], "是"),
    ("D_neg", "com.google.antigravity", [], "", "", "ceshi", ["测试", "侧室", "册式"], "测试"),
    ("D_neg", "com.apple.Notes", [], "", "你说的确实是客观", "shishi", ["事实", "试试", "实时"], "事实"),
    ("D_neg", "com.tencent.xinWeChat", [], "", "刚才在游戏厅打了一把", "duizhan", ["对战", "堆栈", "对站"], "对战"),
    ("D_neg", "com.tencent.xinWeChat", [], "", "这件事我们明天再", "shishi", ["试试", "事实", "实时"], "试试"),
    ("D_neg", "com.apple.Notes", [], "", "这台机器的性能已经非常", "jianquan", ["健全", "鉴权"], "健全"),
    ("D_neg", "com.apple.Notes", [], "", "老家是一个很安静的小", "xiancheng", ["县城", "线程", "现成"], "县城"),
    ("D_neg", "com.apple.Notes", [], "", "这批货物的质量确实是", "xiancheng", ["现成", "线程", "县城"], "现成"),

    # (E) Personal L1/L2 memory homophones (6 cases)
    ("E_mem", "com.google.antigravity", ["三行拼音需要保持输入流畅稳定"], "", "我们正在优化", "sanhangpinyin", ["散行拼音", "三行拼音", "三航拼音"], "三行拼音"),
    ("E_mem", "com.google.antigravity", ["幽灵面板不能抢走输入焦点"], "", "每次更新都会调整", "youlingmianban", ["幽灵棉板", "幽灵面板"], "幽灵面板"),
    ("E_mem", "com.google.antigravity", ["我们要用留出集验证最终准确率"], "", "不要在测试前泄露", "liuchuji", ["流出去", "留出集", "流初集"], "留出集"),
    ("E_mem", "com.openai.codex", ["三行拼音默认使用均衡体验预设"], "", "这次改动只针对", "sanhangpinyin", ["散行拼音", "三行拼音"], "三行拼音"),
    ("E_mem", "com.openai.codex", ["幽灵面板显示在光标右侧不重叠"], "", "请检查", "youlingmianban", ["幽灵棉板", "幽灵面板"], "幽灵面板"),
    ("E_mem", "com.openai.codex", ["留出集守门可以防止个人微调退化"], "", "微调完成后必须通过", "liuchuji", ["流出急", "留出集"], "留出集"),
]


def post_rerank(url: str, payload: dict) -> tuple[dict, float]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.loads(r.read())
    return data, (time.perf_counter() - t0) * 1000.0


def percentile(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    idx = q * (len(s) - 1)
    lo, hi = math.floor(idx), math.ceil(idx)
    return s[lo] + (s[hi] - s[lo]) * (idx - lo)


def run_benchmark(url: str, out_path: Path) -> int:
    # Warmup
    post_rerank(url, {
        "app": "com.google.antigravity",
        "session": "eval-warmup",
        "history": [],
        "in_msg": "",
        "prefix": "先看看",
        "pinyin": "rizhi",
        "candidates": ["日志", "励志"],
        "req_id": 1,
    })

    by_cat: dict[str, dict] = {}
    first_lats: list[float] = []
    cached_lats: list[float] = []
    details: list[dict] = []

    run_id = int(time.time() * 1000) % 100_000_000
    for i, (cat, app, history, in_msg, prefix, pinyin, cands, expected) in enumerate(CASES, start=1):
        sess = f"eval-rr-{run_id}-{i}"
        body = {
            "app": app,
            "session": sess,
            "history": history,
            "in_msg": in_msg,
            "prefix": prefix,
            "pinyin": pinyin,
            "candidates": cands,
            "req_id": i * 10,
        }
        res, http_ms = post_rerank(url, body)
        before_ok = cands[0] == expected
        after_top = res["candidates"][0]
        after_ok = after_top == expected

        # Verify invariants
        assert sorted(res["order"]) == list(range(len(cands))), f"Bad order: {res}"
        assert res["candidates"] == [cands[k] for k in res["order"]], f"Bad cands: {res}"
        assert res["changed"] == (res["order"] != list(range(len(cands))))

        st = by_cat.setdefault(cat, {"n": 0, "before": 0, "after": 0, "changed": 0, "regressions": 0})
        st["n"] += 1
        st["before"] += int(before_ok)
        st["after"] += int(after_ok)
        st["changed"] += int(res["changed"])
        if before_ok and not after_ok:
            st["regressions"] += 1

        if cat != "D_neg" or prefix:
            first_lats.append(res["latency_ms"])
            # 2nd-keystroke cached check on same context
            body_c = {**body, "req_id": i * 10 + 1}
            res_c, _ = post_rerank(url, body_c)
            cached_lats.append(res_c["latency_ms"])

        details.append({
            "cat": cat,
            "pinyin": pinyin,
            "expected": expected,
            "before": cands[0],
            "after": after_top,
            "changed": res["changed"],
            "latency_ms": res["latency_ms"],
        })

    tot_n = len(CASES)
    tot_before = sum(v["before"] for v in by_cat.values())
    tot_after = sum(v["after"] for v in by_cat.values())
    tot_reg = sum(v["regressions"] for v in by_cat.values())
    neg_st = by_cat.get("D_neg", {"n": 1, "regressions": 0})
    neg_reg_rate = neg_st["regressions"] / max(1, neg_st["n"])

    lines = [
        "# 本地 LLM 同音候选词重排评测报告（`POST /rerank`）",
        "",
        f"- 日期：{time.strftime('%Y-%m-%d %H:%M')}",
        f"- 服务端点：`{url}`（`Qwen3-1.7B-Base`，纯本机 `127.0.0.1`）",
        f"- 用例总数：{tot_n} 例（合成通用测试集，零隐私/零真实语料原文）",
        "",
        "## 1. 总体结果",
        "",
        "| 指标 | 重排前（Rime 默认） | 重排后（LLM + L2） | 变化 |",
        "|---|---:|---:|---:|",
        f"| 总体 Top-1 准确率 | {tot_before}/{tot_n} ({tot_before/tot_n*100:.1f}%) | **{tot_after}/{tot_n} ({tot_after/tot_n*100:.1f}%)** | +{(tot_after-tot_before)/tot_n*100:.1f} pp |",
        f"| D 类肌肉记忆退化率 | — | **{neg_st['regressions']}/{neg_st['n']} ({neg_reg_rate*100:.1f}%)** | 目标 0.0% |",
        f"| 全部用例退化数 | — | {tot_reg} | — |",
        f"| 首次探测延迟 p50 / p95 | — | {percentile(first_lats, 0.5):.1f} ms / {percentile(first_lats, 0.95):.1f} ms | 非缓存 |",
        f"| 共享缓存命中延迟 p50 / p95 | — | **{percentile(cached_lats, 0.5):.2f} ms / {percentile(cached_lats, 0.95):.2f} ms** | `_step1_cache` |",
        "",
        "## 2. 分组准确率",
        "",
        "| 分组 | 用例数 | 重排前 Top-1 | 重排后 Top-1 | 触发重排 | 退化数 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    cat_labels = {
        "A_tech": "A. 技术/工程同音词",
        "B_grammar": "B. 语法虚词（在/再、的/地/得 等）",
        "C_heal": "C. 跨词边界 Token Healing",
        "D_neg": "D. 肌肉记忆负样本（防误改）",
        "E_mem": "E. 个人 L1/L2 记忆词",
    }
    for key in ("A_tech", "B_grammar", "C_heal", "D_neg", "E_mem"):
        st = by_cat[key]
        lines.append(
            f"| {cat_labels[key]} | {st['n']} | {st['before']}/{st['n']} ({st['before']/st['n']*100:.1f}%) | "
            f"{st['after']}/{st['n']} ({st['after']/st['n']*100:.1f}%) | {st['changed']} | {st['regressions']} |"
        )
    lines.append("")
    lines.append("## 3. 说明")
    lines.append("")
    lines.append("- 所有候选竞争严格限定在与首候选等长的纯汉字候选内，非汉字与短候选保持原位不动。")
    lines.append("- 零上文（空 `prefix`/`in_msg`/`history`）时直接返回 `changed: false`，零 GPU 开销且不破坏盲打肌肉记忆。")
    lines.append("- 首次探测复用 `llama-server` 热 KV 缓存；同一上下文连续键入拼音字母时直接命中 `_step1_cache`，延迟在亚毫秒级。")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(
        json.dumps(
            {
                "total": tot_n,
                "before": f"{tot_before}/{tot_n} ({tot_before/tot_n*100:.1f}%)",
                "after": f"{tot_after}/{tot_n} ({tot_after/tot_n*100:.1f}%)",
                "neg_regression": f"{neg_st['regressions']}/{neg_st['n']} ({neg_reg_rate*100:.1f}%)",
                "first_p50_ms": round(percentile(first_lats, 0.5), 2),
                "first_p95_ms": round(percentile(first_lats, 0.95), 2),
                "cached_p50_ms": round(percentile(cached_lats, 0.5), 3),
                "cached_p95_ms": round(percentile(cached_lats, 0.95), 3),
                "by_cat": by_cat,
                "report": str(out_path),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = ap.parse_args()
    return run_benchmark(args.url, args.out)


if __name__ == "__main__":
    raise SystemExit(main())
