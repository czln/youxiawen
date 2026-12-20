#!/usr/bin/env python3
"""Turn data/corpus.jsonl into continuation cases: (context, prefix) -> real continuation.

Outputs (gitignored):
  --mode char (default): data/cases/dev.jsonl, data/cases/test.jsonl, data/cases/summary.json
  --mode word:           data/cases/dev_word.jsonl, data/cases/test_word.jsonl, data/cases/word_summary.json
  --mode both:           both sets of files
Deterministic for a given corpus + config.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import random
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import chinese_words as cw  # noqa: E402
from retriever import parse_ts_key  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
HAN_RE = re.compile(r"[\u4e00-\u9fff]")
SENT_END_RE = re.compile(r"[。！？!?；;\n]")
CLAUSE_RE = re.compile(r"[，,、：:]")
PLACEHOLDER_RE = re.compile(r"<(?:KEY|ID|CARD|PHONE|EMAIL|URL|IP|SECRET)>")
APP_NAMES = {"codex": "Codex", "antigravity": "Antigravity", "opencode": "OpenCode"}


def split_sentences(text: str) -> list[tuple[int, str]]:
    """Return (start_offset, sentence) pairs, sentence without its terminator, stripped."""
    out, start = [], 0
    for m in SENT_END_RE.finditer(text + "\n"):
        seg = text[start:m.start()]
        lead = len(seg) - len(seg.lstrip())
        seg = seg.strip()
        if seg:
            out.append((start + lead, seg))
        start = m.end()
    return out


def cut_points(sentence: str, prefix_lengths, clause_k) -> list[tuple[str, int, int]]:
    """(kind, position, k): prefix = sentence[position:position+k]."""
    pts = [("sent", 0, k) for k in prefix_lengths]
    for m in CLAUSE_RE.finditer(sentence):
        pos = m.end()
        while pos < len(sentence) and sentence[pos].isspace():
            pos += 1
        if pos < len(sentence):
            pts.append(("clause", pos, clause_k))
    return pts


def word_cut_points(sentence: str, vocab: set[str] | None = None) -> list[tuple[str, int, int]]:
    """Word-boundary (kind, position, k) cuts using forward maximum matching."""
    pts: list[tuple[str, int, int]] = []
    words = cw.segment_words(sentence, vocab)
    w1_used, k1 = 0, 0
    if words:
        if len(words[0]) >= 2:
            w1_used, k1 = 1, len(words[0])
            pts.append(("sent-w1", 0, k1))
        elif len(words) >= 2:
            w1_used, k1 = 2, len(words[0]) + len(words[1])
            pts.append(("sent-w1", 0, k1))

        w2_used = 3 if w1_used == 2 else 2
        if len(words) >= w2_used:
            k2 = sum(len(w) for w in words[:w2_used])
            if k2 >= 3 and k2 != k1:
                pts.append(("sent-w2", 0, k2))

    for m in CLAUSE_RE.finditer(sentence):
        pos = m.end()
        while pos < len(sentence) and sentence[pos].isspace():
            pos += 1
        if pos < len(sentence):
            cwords = cw.segment_words(sentence[pos:], vocab)
            if cwords:
                if len(cwords[0]) >= 2:
                    pts.append(("clause-w1", pos, len(cwords[0])))
                elif len(cwords) >= 2:
                    pts.append(("clause-w1", pos, len(cwords[0]) + len(cwords[1])))
    return pts


def history_for(prev_texts: list[str], max_msgs: int, max_chars: int) -> list[str]:
    hist, total = [], 0
    for t in reversed(prev_texts[-max_msgs:]):
        t = t.replace("\n", " ").strip()
        if total + len(t) > max_chars:
            t = t[-(max_chars - total):] if max_chars - total > 20 else ""
        if not t:
            break
        hist.insert(0, t)
        total += len(t)
    return hist


def _sort_msgs_and_batch_by_ts(msgs: list[dict]) -> list[list[dict]]:
    """Sort messages chronologically using `parse_ts_key` and group identical timestamps together.

    All messages sharing the same parsed timestamp key are evaluated against `prev` from strictly
    earlier timestamps before any message in the batch is appended to `prev`.
    """
    keyed = []
    for idx, m in enumerate(msgs):
        tk = parse_ts_key(m.get("ts", ""))
        sk = (tk[0], str(tk[1]) if tk[0] == 1 else tk[1]) if tk is not None else (2, str(m.get("ts", "")))
        keyed.append((sk, str(m.get("id", "")), idx, m))
    keyed.sort(key=lambda r: (r[0], r[1], r[2]))
    batches: list[list[dict]] = []
    prev_sk = None
    for sk, _mid, _idx, m in keyed:
        if prev_sk is None or sk != prev_sk:
            batches.append([m])
            prev_sk = sk
        else:
            batches[-1].append(m)
    return batches


def make_cases(corpus: list[dict], cfg: dict) -> list[dict]:
    by_session = collections.defaultdict(list)
    for m in corpus:
        by_session[(m["source"], m["session"])].append(m)
    cases = []
    for key in sorted(by_session):
        batches = _sort_msgs_and_batch_by_ts(by_session[key])
        prev: list[str] = []
        for batch in batches:
            hist = history_for(prev, cfg["history_max_msgs"], cfg["history_max_chars"])
            for m in batch:
                text = m["text"]
                for si, (start, sent) in enumerate(split_sentences(text)):
                    if len(HAN_RE.findall(sent)) < cfg["min_han_per_sentence"] or PLACEHOLDER_RE.search(sent):
                        continue
                    for kind, pos, k in cut_points(sent, cfg["prefix_lengths"], cfg["clause_prefix_length"]):
                        prefix = sent[pos:pos + k]
                        rest = sent[pos + k:]
                        if len(prefix) < k or len(rest.strip()) < 2 or not HAN_RE.search(prefix):
                            continue
                        if rest and prefix[-1].isascii() and prefix[-1].isalnum() \
                                and rest[0].isascii() and rest[0].isalnum():
                            continue  # don't cut inside an English word / number
                        target = rest[: cfg["max_target_chars"]]
                        in_msg = text[: start + pos][-cfg["in_msg_max_chars"]:]
                        cases.append({
                            "id": f"{m['id']}-{si}-{pos}-{k}",
                            "msg_id": m["id"],
                            "source": m["source"],
                            "app": APP_NAMES.get(m["source"], m["source"]),
                            "session": m["session"],
                            "ts": m["ts"],
                            "history": hist,
                            "in_msg": in_msg,
                            "prefix": prefix,
                            "target": target,
                            "target_truncated": len(rest) > cfg["max_target_chars"],
                            "kind": kind,
                            "k": k,
                        })
            for m in batch:
                prev.append(m["text"])
    return cases


def make_word_cases(corpus: list[dict], cfg: dict, vocab: set[str] | None = None) -> list[dict]:
    use_vocab = cw.load_vocab() if vocab is None else vocab
    by_session = collections.defaultdict(list)
    for m in corpus:
        by_session[(m["source"], m["session"])].append(m)
    cases = []
    for key in sorted(by_session):
        batches = _sort_msgs_and_batch_by_ts(by_session[key])
        prev: list[str] = []
        for batch in batches:
            hist = history_for(prev, cfg["history_max_msgs"], cfg["history_max_chars"])
            for m in batch:
                text = m["text"]
                for si, (start, sent) in enumerate(split_sentences(text)):
                    if len(HAN_RE.findall(sent)) < cfg["min_han_per_sentence"] or PLACEHOLDER_RE.search(sent):
                        continue
                    for kind, pos, k in word_cut_points(sent, use_vocab):
                        prefix = sent[pos:pos + k]
                        rest = sent[pos + k:]
                        min_k = 3 if kind == "sent-w2" else 2
                        if len(prefix) < min_k or len(rest.strip()) < 2 or not HAN_RE.search(prefix):
                            continue
                        if rest and prefix[-1].isascii() and prefix[-1].isalnum() \
                                and rest[0].isascii() and rest[0].isalnum():
                            continue
                        target = rest[: cfg["max_target_chars"]]
                        in_msg = text[: start + pos][-cfg["in_msg_max_chars"]:]
                        cases.append({
                            "id": f"{m['id']}-{si}-{pos}-{kind}",
                            "msg_id": m["id"],
                            "source": m["source"],
                            "app": APP_NAMES.get(m["source"], m["source"]),
                            "session": m["session"],
                            "ts": m["ts"],
                            "history": hist,
                            "in_msg": in_msg,
                            "prefix": prefix,
                            "target": target,
                            "target_truncated": len(rest) > cfg["max_target_chars"],
                            "kind": kind,
                            "k": k,
                        })
            for m in batch:
                prev.append(m["text"])
    return cases


def _ts_sort_key(ts: object) -> tuple[int, int | str]:
    tk = parse_ts_key(ts)
    if tk is None:
        return (2, str(ts or ""))
    return (tk[0], str(tk[1]) if tk[0] == 1 else tk[1])


def test_session_keys(cases: list[dict], test_fraction: float) -> set[tuple[str, str]]:
    """Return {(source, session)} assigned to test when splitting cases chronologically."""
    first_ts: dict[tuple[str, str], tuple[int, int | str]] = {}
    counts: collections.Counter[tuple[str, str]] = collections.Counter()
    for c in cases:
        key = (c["source"], c["session"])
        counts[key] += 1
        tsk = _ts_sort_key(c["ts"])
        if key not in first_ts or tsk < first_ts[key]:
            first_ts[key] = tsk
    order = sorted(first_ts, key=lambda k: (first_ts[k], k), reverse=True)
    test_keys, n = set(), 0
    for k in order:
        if n >= test_fraction * len(cases):
            break
        test_keys.add(k)
        n += counts[k]
    return test_keys


def split_dev_test(
    cases: list[dict],
    test_fraction: float,
    test_keys: set[tuple[str, str]] | None = None,
    known_keys: set[tuple[str, str]] | None = None,
    test_cutoff: tuple[tuple[int, int | str], tuple[str, str]] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Latest sessions (by first timestamp) go to test until test_fraction of cases is reached."""
    if test_keys is None:
        test_keys = test_session_keys(cases, test_fraction)
        dev = [c for c in cases if (c["source"], c["session"]) not in test_keys]
        test = [c for c in cases if (c["source"], c["session"]) in test_keys]
        return dev, test

    first_ts: dict[tuple[str, str], tuple[int, int | str]] = {}
    for c in cases:
        key = (c["source"], c["session"])
        tsk = _ts_sort_key(c["ts"])
        if key not in first_ts or tsk < first_ts[key]:
            first_ts[key] = tsk

    def is_test(c: dict) -> bool:
        key = (c["source"], c["session"])
        if key in test_keys:
            return True
        if known_keys is not None and key not in known_keys and test_cutoff is not None:
            return (first_ts[key], key) >= test_cutoff
        return False

    dev = [c for c in cases if not is_test(c)]
    test = [c for c in cases if is_test(c)]
    return dev, test


def split_word_cases_aligned(
    word_cases: list[dict],
    char_cases: list[dict],
    test_fraction: float,
) -> tuple[list[dict], list[dict]]:
    """Split word_cases using the exact dev/test session assignment derived from char_cases."""
    char_first_ts: dict[tuple[str, str], tuple[int, int | str]] = {}
    for c in char_cases:
        key = (c["source"], c["session"])
        tsk = _ts_sort_key(c["ts"])
        if key not in char_first_ts or tsk < char_first_ts[key]:
            char_first_ts[key] = tsk
    t_keys = test_session_keys(char_cases, test_fraction)
    known = set(char_first_ts)
    cutoff = min(((char_first_ts[k], k) for k in t_keys), default=None)
    return split_dev_test(word_cases, test_fraction, test_keys=t_keys, known_keys=known, test_cutoff=cutoff)


def downsample(cases: list[dict], n: int | None, seed: int) -> list[dict]:
    if not n or len(cases) <= n:
        return cases
    rnd = random.Random(seed)
    keep = set(rnd.sample(range(len(cases)), n))
    return [c for i, c in enumerate(cases) if i in keep]


def summarize(cases: list[dict]) -> dict:
    return {
        "cases": len(cases),
        "sessions": len({(c["source"], c["session"]) for c in cases}),
        "by_source": dict(collections.Counter(c["source"] for c in cases)),
        "by_kind_k": dict(collections.Counter(f"{c['kind']}-k{c['k']}" for c in cases)),
        "with_history": sum(1 for c in cases if c["history"]),
        "with_in_msg": sum(1 for c in cases if c["in_msg"].strip()),
        "avg_target_chars": round(sum(len(c["target"]) for c in cases) / max(1, len(cases)), 2),
    }


def summarize_word(cases: list[dict]) -> dict:
    base = summarize(cases)
    base["by_kind"] = dict(collections.Counter(c["kind"] for c in cases))
    base["avg_prefix_chars"] = round(sum(len(c["prefix"]) for c in cases) / max(1, len(cases)), 2)
    return base


def write_jsonl(path: Path, rows: list[dict]) -> str:
    data = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows)
    path.write_text(data)
    return hashlib.sha256(data.encode()).hexdigest()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--corpus", type=Path, default=ROOT / "data/corpus.jsonl")
    ap.add_argument("--config", type=Path, default=ROOT / "eval/config.json")
    ap.add_argument("--out-dir", type=Path, default=ROOT / "data/cases")
    ap.add_argument("--max-cases", type=int, default=0, help="optional downsample per split")
    ap.add_argument("--mode", choices=("char", "word", "both"), default="char",
                    help="case cut mode: char (default), word, or both")
    ap.add_argument("--dict-path", type=Path, default=None,
                    help="optional Rime dict.yaml path for word mode")
    args = ap.parse_args(argv)
    cfg = json.loads(args.config.read_text())["cases"]
    corpus = [json.loads(l) for l in args.corpus.read_text().splitlines() if l.strip()]
    args.out_dir.mkdir(parents=True, exist_ok=True)

    char_cases = make_cases(corpus, cfg)
    summary_to_print: dict = {}

    if args.mode in ("char", "both"):
        dev, test = split_dev_test(char_cases, cfg["test_fraction"])
        dev = downsample(dev, args.max_cases, cfg["seed"])
        test = downsample(test, args.max_cases, cfg["seed"] + 1)
        summary = {
            "dev": {**summarize(dev), "sha256": write_jsonl(args.out_dir / "dev.jsonl", dev)},
            "test": {**summarize(test), "sha256": write_jsonl(args.out_dir / "test.jsonl", test)},
        }
        (args.out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
        summary_to_print = summary if args.mode == "char" else {"char": summary}

    if args.mode in ("word", "both"):
        vocab = cw.load_vocab(args.dict_path)
        word_cases = make_word_cases(corpus, cfg, vocab=vocab)
        dev_w, test_w = split_word_cases_aligned(word_cases, char_cases, cfg["test_fraction"])
        dev_w = downsample(dev_w, args.max_cases, cfg["seed"])
        test_w = downsample(test_w, args.max_cases, cfg["seed"] + 1)
        word_summary = {
            "dev": {**summarize_word(dev_w), "sha256": write_jsonl(args.out_dir / "dev_word.jsonl", dev_w)},
            "test": {**summarize_word(test_w), "sha256": write_jsonl(args.out_dir / "test_word.jsonl", test_w)},
        }
        (args.out_dir / "word_summary.json").write_text(json.dumps(word_summary, ensure_ascii=False, indent=2))
        if args.mode == "word":
            summary_to_print = word_summary
        else:
            summary_to_print["word"] = word_summary

    print(json.dumps(summary_to_print, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
