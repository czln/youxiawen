#!/usr/bin/env python3
"""Synthetic Rime + local AI replay. Uses no conversation files or active input method."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
import json
from pathlib import Path
import secrets
import socket
import sys

import ai_daemon as aid
import chinese_words as cw
from eval_phrase_chaining import key_savings, _save
from pinyin_dict import PinyinMatcher
import rime_key_probe as rime


@dataclass(frozen=True)
class Suggestion:
    text: str
    matched_head: str = ""

    @classmethod
    def from_response(cls, response: dict, composing: bool) -> Suggestion:
        if any(response.get(k) for k in ("error", "stale", "not_ready", "warming_up", "sleeping")):
            raise ValueError("Incomplete synthetic prediction")
        text = response.get("text")
        if not isinstance(text, str) or response.get("show") is not bool(text):
            raise ValueError("Inconsistent response")
        head = response.get("matched_head", "")
        if text and composing and (response.get("replace_composing") is not True or not text.startswith(head)):
            raise ValueError("Cannot accept this composing suggestion")
        return cls(text, head)


@dataclass(frozen=True)
class Task:
    prefix: str
    head: str
    tail: str
    head_py: str
    tail_py: str
    alternative: str

    @property
    def target(self) -> str:
        return self.head + self.tail


TASK_FILE = Path(__file__).resolve().parents[1] / "eval/key-savings-tasks.json"
MODES = ("cold", "stable", "fork", "reverse_fork")


def load_tasks(suite: str) -> list[Task]:
    # Fixed synthetic histories. The target never goes into a request except
    # as a deliberately seeded past message in the repeat conditions.
    return [Task(**item) for item in json.loads(TASK_FILE.read_text(encoding="utf-8"))[suite]]


def spellings(syllables: str) -> tuple[str, str]:
    words = syllables.split()
    return "".join(w[0] for w in words), "".join(words)


def plans(task: Task) -> list[tuple[str, ...]]:
    # Permit continuous typing, split typing, initials and mixed spelling.
    pairs = [(a, b) for a in spellings(task.head_py) for b in spellings(task.tail_py)]
    return [(a + b,) for a, b in pairs] + pairs


def cue(task: Task, letters: str) -> str:
    """Observe one fixed point on the baseline path, after up to three syllables."""
    initials, full = spellings(task.head_py)
    n = min(3, len(initials))
    if letters == full or letters in (full + tail for tail in spellings(task.tail_py)):
        return "".join(task.head_py.split()[:n])
    return initials[:n]


def prepare(tasks: list[Task], probe) -> dict:
    needed = set()
    for task in tasks:
        for route in plans(task):
            targets = (task.target,) if len(route) == 1 else (task.head, task.tail)
            needed.update(zip(route, targets))
    keys = {letters for letters, _ in needed}
    keys.update(cue(task, route[0]) for task in tasks for route in plans(task))
    data = {r["keys"]: dict(r, commits=[r["commit"]] if r["commit"] and not r["partial"] else [])
            for r in probe(sorted(keys))}
    # A visible candidate can be a partial selection. Actually press the digit.
    numbered = {
        letters + str(i): (letters, target)
        for letters, target in needed if target not in data[letters]["commits"]
        for i, word in enumerate(data[letters]["candidates"], 1) if word == target
    }
    for result in probe(sorted(numbered)):
        letters, target = numbered[result["keys"]]
        if not result["partial"] and result["commit"] == target:
            data[letters]["commits"].append(target)
    return data


def cheapest(task: Task, data: dict) -> tuple[str, ...]:
    def valid(route):
        targets = (task.target,) if len(route) == 1 else (task.head, task.tail)
        return all(target in data[k]["commits"] for k, target in zip(route, targets))

    paths = [p for p in plans(task) if valid(p)]
    if not paths:
        raise ValueError("No verified Rime route for a fixed task")
    return min(paths, key=lambda p: sum(len(k) + 1 for k in p))


def run_task(task: Task, data: dict, predict, *, start_typing: bool = False) -> Counter:
    """Use the same Rime plan on a miss and charge one key for every whole Tab."""
    route = cheapest(task, data)
    plain = sum(len(k) + 1 for k in route)
    c = Counter(final_chars=len(task.target), baseline_keys=plain, tasks=1, requests=0, shown=0, wrong=0,
                tab_accepts=0, second_tab_accepts=0, handoffs=0)

    def ask(prefix, composing=None):
        result = predict(prefix, composing)
        target = task.target if prefix == task.prefix else task.tail
        c["requests"] += 1
        c["shown"] += bool(result.text)
        c["wrong"] += not target.startswith(result.text)
        return result

    def accept(cost, second=False):
        c["tab_accepts"] += 1
        c["second_tab_accepts"] += second
        c["assisted_keys"] = cost + 1
        return c

    def finish_head(cost, tab):
        if tab:
            c["tab_accepts"] += 1
        if ask(task.prefix + task.head).text == task.tail:
            return accept(cost, second=tab)
        c["assisted_keys"] = cost + remaining
        return c

    remaining = min((len(k) + 1 for k in spellings(task.tail_py) if task.tail in data[k]["commits"]), default=None)
    # Accept only whole correct units. Never take a split if the fallback
    # already costs more than completing the original route.
    point = cue(task, route[0])
    points = [] if start_typing else [""]
    if len(point) >= 2:  # macOS does not send a single-letter composing request
        points.append(point)
    for typed in points:
        if not route[0].startswith(typed):
            raise ValueError("Invalid composing point")
        comp = None
        if typed:
            comp = {"preview": data[typed]["preview"], "candidates": data[typed]["candidates"][:5], "pinyin": typed}
        result = ask(task.prefix, comp)
        text = result.text
        if text == task.target:
            return accept(len(typed))
        if text == task.head and remaining is not None and len(typed) + 1 + remaining <= plain:
            return finish_head(len(typed) + 1, tab=True)
        if (len(route) == 2 and typed == route[0] and text.startswith(task.head)
                and len(text) > len(task.head)):
            # macOS can hand the remaining composing ghost directly to the
            # user after an aligned normal commit. An exact continuation
            # would already have been accepted above. Do not ask a second time.
            matched = result.matched_head
            if comp["preview"].startswith(task.head) or (matched and (
                    matched.startswith(task.head) or task.head.startswith(matched))):
                c["handoffs"] += 1
                c["assisted_keys"] = plain
                return c
    if len(route) == 2:
        return finish_head(len(route[0]) + 1, tab=False)
    c["assisted_keys"] = plain
    return c


def evaluate(tasks, data, new_predictor, *, start_typing: bool = False):
    def report(counts):
        return {"counts": dict(counts), "metrics": key_savings(
            counts["final_chars"], counts["baseline_keys"], counts["assisted_keys"]
        )}

    total = Counter()
    groups = {}
    for mode in MODES:
        counts = Counter()
        for task in tasks:
            a, b = task.prefix + task.target, task.prefix + task.alternative
            history = {"cold": [], "stable": [a], "fork": [a, b] * 2, "reverse_fork": [b, a] * 2}[mode]
            counts.update(run_task(task, data, new_predictor(history), start_typing=start_typing))
        total.update(counts)
        groups[mode] = report(counts)
    return {"mode": "synthetic_key_replay", "start_typing": start_typing, "groups": groups, **report(total)}


def replay(model: Path, *, suite: str = "office", start_typing: bool = False) -> dict:
    tasks = load_tasks(suite)
    with rime.public_profile() as profile:
        data = prepare(tasks, lambda keys: rime.probe(keys, profile=profile))
        report = replay_model(model, data, profile.parent / "AI" / "lexicon", tasks, start_typing=start_typing)
        return {**report, "suite": suite}


def replay_model(model: Path, data: dict, lex: Path, tasks: list[Task], *, start_typing: bool = False) -> dict:
    table = lex / "rime_ice.dict.yaml"
    if not table.is_file() or not (lex / "cn_dicts" / "8105.dict.yaml").is_file():
        raise ValueError("Missing public dictionary")
    matcher = PinyinMatcher(dict_path=table)
    vocab = cw.CompactWordSet.load_binary(lex / "compact_vocab.bin")
    if not vocab:
        raise ValueError("Missing public vocabulary")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = aid.LocalLlamaServer(model, port=port, api_key=secrets.token_urlsafe(32))

    def new_predictor(history):
        state = aid.DaemonState(model_path=model, llama_server=server, corpus_path=None, history_path=None,
                                vocab_loader=lambda: vocab, pinyin_matcher=matcher)
        state.initialize(start_llama=False)
        ctx = dict(app="com.apple.TextEdit", session="synthetic")
        for text in history:
            if not state.record(dict(ctx, text=text))["recorded"]:
                raise ValueError("Synthetic record rejected")
        req_id = 0

        def predict(prefix, composing):
            nonlocal req_id
            req_id += 1
            response = state.predict(dict(ctx, prefix=prefix, req_id=req_id, history=[], composing=composing))
            return Suggestion.from_response(response, composing is not None)

        return predict

    try:
        server.start()
        return evaluate(tasks, data, new_predictor, start_typing=start_typing)
    finally:
        server.stop()
        vocab.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="固定合成任务的 Rime 按键模拟（仅 macOS）。")
    parser.add_argument("--model", type=Path, default=aid.DEFAULT_MODEL)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--suite", choices=("office", "daily"), default="office", help="固定办公或日常短语任务")
    parser.add_argument("--start-typing", action="store_true", help="直接开始打拼音，跳过前文刚刚上屏的首次预测")
    args = parser.parse_args(argv)
    if not args.model.is_file():
        parser.error("请指定本机已有的 GGUF 模型。")
    for source in (args.model, TASK_FILE):
        if args.out and (args.out.resolve() == source.resolve() or (args.out.exists() and args.out.samefile(source))):
            parser.error("输出不能覆盖输入文件。")
    try:
        report = replay(args.model, suite=args.suite, start_typing=args.start_typing)
        result = json.dumps(report, indent=2, allow_nan=False) + "\n"
        if args.out:
            _save(args.out, result)
    except Exception as exc:
        parser.error(f"合成回放失败（{type(exc).__name__}）。请检查 macOS 构建产物、工具链和本机模型服务。")
    sys.stdout.write(result)


if __name__ == "__main__":
    main()
