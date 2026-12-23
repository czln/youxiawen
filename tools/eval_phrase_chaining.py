#!/usr/bin/env python3
"""Aggregate-only two-step Tab replay, or independent anonymous typing counts."""
from __future__ import annotations

import argparse
import json
import re
import secrets
import socket
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Collection, Iterable
from itertools import accumulate, islice
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import ai_daemon as aid  # noqa: E402
import chinese_words as cw  # noqa: E402
import eval_metrics as em  # noqa: E402
from decoder import CompletionDecoder  # noqa: E402
from retriever import PersonalMemory  # noqa: E402

ROOT = TOOLS_DIR.parent
HAN = re.compile(r"[\u3400-\u9fff]+")
COUNT_KEYS = (
    "n shown multi_candidate chars correct_chars wrong_chars hit2 exact exact_chars "
    "len1 len2_6 len7_plus full_memory han han2_6 han_exact han2_6_exact "
    "han_before_han han_inside_word_proxy next_possible next_shown next_exact "
    "next_exact_chars both_2_6_han_exact"
).split()
BEHAVIOR_KEYS = {"final_chars", "keystrokes", "tab_accepts", "corrected_within_2s"}
CHAIN_KEYS = BEHAVIOR_KEYS | {"first_tab_accepts", "second_shown", "second_tab_accepts", "second_visible_ms_total"}


def _ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 6) if denominator else None


def _latency(samples: list[float]) -> dict:
    return {
        "n": len(samples),
        "p50": round(em.percentile(samples, 0.50), 2) if samples else None,
        "p95": round(em.percentile(samples, 0.95), 2) if samples else None,
    }


def _step(case: dict, decoder: CompletionDecoder, memory: PersonalMemory, threshold: float,
          timings: list[float]) -> tuple[str, dict, list[tuple[str, float]]]:
    start = time.perf_counter()
    examples = memory.retrieve(case, top_k=4, max_chars=280)
    prompt = memory.build_l1_prompt(case, examples)
    extras = memory.prefix_memory_candidates(case, max_cands=3)
    result = decoder.predict(
        prompt, case["prefix"], cache_prompt=True, extra_candidates=extras,
        rerank_bonus_fn=lambda text: memory.ngram_bonus(case, text),
    )
    timings.append((time.perf_counter() - start) * 1000)
    score = result["scores"]["combined"]
    if not 0 <= score <= 1 or not isinstance(result["pred"], str):
        raise ValueError("Invalid decoder result")
    return result["pred"] if score >= threshold else "", result, extras


def evaluate(
    cases: Iterable[dict], decoder: CompletionDecoder, memory: PersonalMemory, *,
    threshold: float = aid.DEFAULT_THRESHOLD, vocab: Collection[str],
) -> dict:
    """Re-decode only after an exact acceptance with some reference text left."""
    if not 0 <= threshold <= 1:
        raise ValueError("Threshold must be in [0, 1]")
    c = Counter(dict.fromkeys(COUNT_KEYS, 0))
    first_ms: list[float] = []
    next_ms: list[float] = []
    for row in cases:
        # Never expose the reference continuation to retrieval or to the decoder.
        case = dict(row)
        target = case.pop("target")
        case.pop("target_truncated", None)
        if not isinstance(target, str) or not target or case.get("suffix"):
            raise ValueError("Replay requires non-empty line-end targets")
        c["n"] += 1
        text, result, extras = _step(case, decoder, memory, threshold, first_ms)
        if not text:
            continue
        measures = em.case_metrics(text, target)
        n = len(text)
        exact = measures["exact_prefix"]
        c["shown"] += 1
        c["multi_candidate"] += result["n_candidates"] > 1
        c["chars"] += n
        c["correct_chars"] += measures["saved"]
        c["wrong_chars"] += measures["wrong_tail"]
        c["hit2"] += measures["hit2"]
        c["exact"] += exact
        c["exact_chars"] += n * exact
        c["len1" if n == 1 else "len2_6" if n <= 6 else "len7_plus"] += 1

        han = bool(HAN.fullmatch(text))
        backed = any(conf >= 0.45 and candidate.startswith(text) for candidate, conf in extras)
        c["full_memory"] += backed
        if han and not backed:
            c["han"] += 1
            c["han2_6"] += 2 <= n <= 6
            c["han_exact"] += exact
            c["han2_6_exact"] += exact and 2 <= n <= 6
            raw = result["raw"]
            if raw.startswith(text) and n < len(raw) and HAN.fullmatch(raw[n]):
                c["han_before_han"] += 1
                boundaries = accumulate(map(len, cw.segment_words(raw, vocab)))
                c["han_inside_word_proxy"] += n not in boundaries

        if not exact or n == len(target):
            continue
        c["next_possible"] += 1
        later = dict(case, prefix=case["prefix"] + text)
        following, _, _ = _step(later, decoder, memory, threshold, next_ms)
        if following:
            c["next_shown"] += 1
            if target[n:].startswith(following):
                c["next_exact"] += 1
                c["next_exact_chars"] += len(following)
                if han and 2 <= n <= 6 and 2 <= len(following) <= 6 and HAN.fullmatch(following):
                    c["both_2_6_han_exact"] += 1

    if not c["n"]:
        raise ValueError("No replay cases")
    # Credit a whole phrase only, charging one character-equivalent per simulated Tab.
    c["net_chars_after_tab_cost"] = c["exact_chars"] + c["next_exact_chars"] - c["exact"] - c["next_exact"]
    return {
        "mode": "offline_replay",
        "threshold": threshold,
        "counts": dict(c),
        "metrics": {
            "show_rate": _ratio(c["shown"], c["n"]),
            "hit2_rate": _ratio(c["hit2"], c["shown"]),
            "exact_prefix_rate": _ratio(c["exact"], c["shown"]),
            "wrong_tail_mean": _ratio(c["wrong_chars"], c["shown"]),
            "length_mean": _ratio(c["chars"], c["shown"]),
            "next_show_rate": _ratio(c["next_shown"], c["next_possible"]),
            "next_exact_given_shown": _ratio(c["next_exact"], c["next_shown"]),
            "next_exact_given_possible": _ratio(c["next_exact"], c["next_possible"]),
            "two_exact_per_case": _ratio(c["next_exact"], c["n"]),
            "net_chars_per_case": _ratio(c["net_chars_after_tab_cost"], c["n"]),
        },
        "latency_ms": {"first": _latency(first_ms), "next": _latency(next_ms)},
    }


def summarize_behavior(rows: Iterable[dict]) -> dict:
    """Aggregate one consistent schema of anonymous per-task counts."""
    counts = Counter()
    for row in rows:
        if row.keys() not in (BEHAVIOR_KEYS, CHAIN_KEYS) or any(type(v) is not int or v < 0 for v in row.values()):
            raise ValueError("Expected four or eight non-negative integer counts")
        if counts and row.keys() != counts.keys():
            raise ValueError("Inconsistent measurement fields across tasks")
        if not row["corrected_within_2s"] <= row["tab_accepts"] <= row["keystrokes"]:
            raise ValueError("Inconsistent acceptance counts")
        if row.keys() == CHAIN_KEYS:
            first, shown, second = row["first_tab_accepts"], row["second_shown"], row["second_tab_accepts"]
            if not second <= shown <= first or first + second > row["tab_accepts"]:
                raise ValueError("Inconsistent chain counts")
            # A third acceptance is only possible after an accepted second segment.
            if second == 0 and row["tab_accepts"] != first:
                raise ValueError("Extra acceptances without an accepted second segment")
            if shown == 0 and row["second_visible_ms_total"]:
                raise ValueError("Visibility time without a visible second segment")
        counts.update(row)
    if not counts:
        raise ValueError("No counts supplied")
    metrics = {
        "keystrokes_per_100_chars": _ratio(100 * counts["keystrokes"], counts["final_chars"]),
        "correction_rate_2s": _ratio(counts["corrected_within_2s"], counts["tab_accepts"]),
    }
    if counts.keys() == CHAIN_KEYS:
        metrics.update(
            second_show_rate=_ratio(counts["second_shown"], counts["first_tab_accepts"]),
            second_accept_given_shown=_ratio(counts["second_tab_accepts"], counts["second_shown"]),
            second_accept_given_first=_ratio(counts["second_tab_accepts"], counts["first_tab_accepts"]),
            second_visible_ms_mean=_ratio(counts["second_visible_ms_total"], counts["second_shown"]),
        )
    return {"mode": "observed_counts", "counts": dict(counts), "metrics": metrics}


def key_savings(final_chars: int, baseline_keys: int, assisted_keys: int) -> dict:
    """Pool key counts over matched tasks before normalizing by final length."""
    saved = baseline_keys - assisted_keys
    return {
        "baseline_keystrokes_per_100_chars": _ratio(100 * baseline_keys, final_chars),
        "keystrokes_per_100_chars": _ratio(100 * assisted_keys, final_chars),
        "net_saved_keystrokes_per_100_chars": _ratio(100 * saved, final_chars),
        "net_keystroke_saving_rate": _ratio(saved, baseline_keys),
    }


def compare_behavior(rows: Iterable[dict], baseline_rows: Iterable[dict]) -> dict:
    """Compare AI and plain pinyin on the same ordered tasks using pooled key counts."""
    tasks, baseline = list(rows), list(baseline_rows)
    report = summarize_behavior(tasks)
    plain = summarize_behavior(baseline)["counts"]
    if plain["tab_accepts"] or plain["corrected_within_2s"]:
        raise ValueError("The baseline must use plain pinyin")
    if len(tasks) != len(baseline) or any(
        ai["final_chars"] <= 0 or ai["final_chars"] != base["final_chars"]
        for ai, base in zip(tasks, baseline)
    ):
        raise ValueError("Task counts and positive final lengths must match")
    report.update(mode="paired_observed_counts", task_count=len(tasks), baseline_counts=plain)
    report["metrics"].update(key_savings(plain["final_chars"], plain["keystrokes"], report["counts"]["keystrokes"]))
    return report


def _unique_counts(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("Duplicate count field")
    return row


def _rows(path: Path, *, paired: bool = False) -> Iterable[dict]:
    with path.open(encoding="utf-8") as fp:
        for line in fp:
            # Skipping blank lines in paired files could silently shift task alignment.
            if paired or line.strip():
                row = json.loads(line, object_pairs_hook=_unique_counts if paired else None)
                if not isinstance(row, dict):
                    raise ValueError("Expected a JSON object")
                yield row


def replay(args: argparse.Namespace) -> dict:
    cases = list(islice(_rows(args.cases), args.limit or None))
    if not cases or any(not case.get("ts") or not case.get("msg_id") for case in cases):
        raise ValueError("Missing cases or causal identifiers")
    memory = PersonalMemory(list(_rows(args.corpus)))
    # Explicit dictionary path avoids changing the active input method's cache.
    path = cw.DEFAULT_DICT_PATH if cw.DEFAULT_DICT_PATH.is_file() else cw.RIME_USER_DIR / "rime_ice.dict.yaml"
    vocab = cw.load_vocab(path)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = aid.LocalLlamaServer(args.model, port=port, api_key=secrets.token_urlsafe(32))
    try:
        server.start()
        config = {**aid.DEFAULT_DECODER_CFG, "phrase_vocab": vocab}
        decoder = CompletionDecoder(server, cfg=config, model_path=args.model)
        report = evaluate(cases, decoder, memory, threshold=args.threshold, vocab=vocab)
        report["vocab_size"] = len(vocab)
        return report
    finally:
        server.stop()


def _save(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    f = tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8")
    temporary = Path(f.name)
    try:
        with f:
            f.write(content)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="评测行尾短语连写，仅输出聚合指标。")
    parser.add_argument("--cases", type=Path, default=ROOT / "data/cases/dev_word.jsonl")
    parser.add_argument("--corpus", type=Path, default=ROOT / "data/corpus.jsonl")
    parser.add_argument("--model", type=Path, default=aid.DEFAULT_MODEL)
    parser.add_argument("--threshold", type=float, default=aid.DEFAULT_THRESHOLD)
    parser.add_argument("--limit", type=int, default=0, help="取前 N 个切点，默认 0 表示全部")
    parser.add_argument("--behavior", type=Path, help="仅读取匿名计数 JSONL，跳过离线回放")
    parser.add_argument("--baseline-behavior", type=Path, help="与 --behavior 按任务顺序配对的纯拼音计数 JSONL")
    parser.add_argument("--out", type=Path, help="将汇总 JSON 另存为本地文件")
    args = parser.parse_args(argv)
    if args.limit < 0 or not 0 <= args.threshold <= 1:
        parser.error("请提供非负样本数和 0 到 1 之间的阈值。")
    inputs = ["behavior"] if args.behavior else ["cases", "corpus", "model"]
    if args.baseline_behavior:
        if not args.behavior:
            parser.error("--baseline-behavior 需同时指定 --behavior。")
        inputs.append("baseline_behavior")
    for name in inputs:
        path = getattr(args, name)
        if not path.is_file():
            parser.error(f"缺少本地输入，请用 --{name.replace('_', '-')} 指定已有文件。详见 eval/phrase-chaining.md。")
        if args.out and (path.resolve() == args.out.resolve() or (args.out.exists() and path.samefile(args.out))):
            parser.error("--out 不能覆盖输入文件。")
    try:
        if args.baseline_behavior:
            report = compare_behavior(_rows(args.behavior, paired=True), _rows(args.baseline_behavior, paired=True))
        elif args.behavior:
            report = summarize_behavior(_rows(args.behavior))
        else:
            report = replay(args)
        content = json.dumps(report, indent=2, allow_nan=False) + "\n"
        if args.out:
            _save(args.out, content)
    except FileNotFoundError:
        parser.error("请确认已准备好本地输入文件和 PATH 中的 llama-server。")
    except Exception as exc:
        # Input text and inference responses may be present in exception messages.
        if args.baseline_behavior and isinstance(exc, ValueError):
            parser.error("请检查配对计数格式、任务顺序、正字数及纯拼音基线，详见 eval/phrase-chaining.md。")
        parser.error(f"评测失败（{type(exc).__name__}）。请检查输入格式及本地运行环境。")
    sys.stdout.write(content)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
