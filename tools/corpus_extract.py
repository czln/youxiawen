#!/usr/bin/env python3
"""Extract the user's own typed messages from local AI-tool logs.

Sources (read-only):
  - Codex:       ~/.codex/sessions/**, ~/.codex/archived_sessions/** (item_completed/UserMessage)
                 ~/.codex/history.jsonl
  - OpenCode:    ~/.local/share/opencode/opencode.db (session_message type=user)
  - Antigravity: ~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl
                 (steps with source=USER_EXPLICIT, type=USER_INPUT, <USER_REQUEST> body)

Output (gitignored): data/corpus.jsonl, data/corpus_summary.json
Everything is cleaned and redacted in memory before it is written.
"""
from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
ROOT = Path(__file__).resolve().parent.parent

# Keep the extraction API compatible while the packaged service imports only the filters.
if __package__:
    from .redaction import PLACEHOLDERS, SECRET_RE, find_leaks, redact
else:
    from redaction import PLACEHOLDERS, SECRET_RE, find_leaks, redact

# ---------------------------------------------------------------- cleaning

TAG_BLOCK_RE = re.compile(r"<([A-Z][A-Z0-9_]{2,})(?:\s[^>]*)?>.*?</\1>", re.S)
STRAY_TAG_RE = re.compile(r"</?[A-Z][A-Z0-9_]{2,}(?:\s[^>]*)?>")
FENCE_RE = re.compile(r"```.*?(?:```|\Z)", re.S)
LOG_LINE_RE = re.compile(
    r"^\s*(?:\$ |> |at |Traceback|File \"|\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}|\[\d+\] |"
    r"error:|warning:|Error:|Warning:|npm |\+\+\+ |--- |@@ |diff --git|#\d+ )"
)
HAN_RE = re.compile(r"[\u4e00-\u9fff]")
AUTO_PREFIXES = (
    "The following is the Codex agent history",
    "<environment_context>",
    "<user_instructions>",
    "# AGENTS.md",
    "<turn_aborted>",
)
MAX_CHARS = 2000


def han_ratio(s: str) -> float:
    s2 = re.sub(r"\s", "", s)
    return len(HAN_RE.findall(s2)) / len(s2) if s2 else 0.0


def is_auto_generated(text: str) -> bool:
    t = text.lstrip()
    return any(t.startswith(p) for p in AUTO_PREFIXES)


def clean(text: str, stats: collections.Counter | None = None) -> str:
    stats = stats if stats is not None else collections.Counter()
    n0 = len(text)
    text = TAG_BLOCK_RE.sub("", text)
    text = STRAY_TAG_RE.sub("", text)
    if len(text) != n0:
        stats["tag_removed"] += 1
    t2 = FENCE_RE.sub("\n", text)
    if t2 != text:
        stats["fence_removed"] += 1
    text = t2
    kept = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            kept.append("")
            continue
        if LOG_LINE_RE.match(line):
            stats["log_line_removed"] += 1
            continue
        if len(s) > 60 and han_ratio(s) < 0.2:
            stats["non_prose_line_removed"] += 1
            continue
        kept.append(s)
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    if len(text) > MAX_CHARS:
        stats["truncated"] += 1
        cut = text.rfind("\n", 0, MAX_CHARS)
        text = text[: cut if cut > MAX_CHARS // 2 else MAX_CHARS].strip()
    return text

# ---------------------------------------------------------------- sources

def _lines(path):
    with open(path, errors="ignore") as fh:
        yield from fh


def _iso(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def read_codex(home: Path, notes: dict) -> list[dict]:
    out = []
    files = sorted(glob.glob(str(home / ".codex/sessions/**/*.jsonl"), recursive=True)
                   + glob.glob(str(home / ".codex/archived_sessions/**/*.jsonl"), recursive=True))
    if not files:
        notes["codex"] = "no session files"
    for f in files:
        for line in _lines(f):
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            p = d.get("payload")
            if not isinstance(p, dict) or p.get("type") != "item_completed":
                continue
            item = p.get("item") or {}
            if item.get("type") != "UserMessage":
                continue
            text = "".join(c.get("text", "") for c in item.get("content", []) if isinstance(c, dict))
            out.append({"source": "codex", "session": p.get("thread_id", Path(f).stem),
                        "ts": _iso(p.get("completed_at_ms", 0)), "text": text})
    hist = home / ".codex/history.jsonl"
    if hist.exists():
        for line in _lines(hist):
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            out.append({"source": "codex", "session": d.get("session_id", "history"),
                        "ts": _iso(d.get("ts", 0) * 1000), "text": d.get("text", "")})
    return out


def read_opencode(home: Path, notes: dict) -> list[dict]:
    db = home / ".local/share/opencode/opencode.db"
    if not db.exists():
        notes["opencode"] = "opencode.db not found"
        return []
    out = []
    con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = con.execute(
            "select session_id, time_created, data from session_message where type='user'").fetchall()
    except sqlite3.Error as e:
        notes["opencode"] = f"query failed: {e}"
        con.close()
        return []
    con.close()
    for session, created, data in rows:
        try:
            d = json.loads(data)
        except json.JSONDecodeError:
            continue
        text = d.get("text") or (d.get("metadata") or {}).get("displayText") or ""
        ms = (d.get("time") or {}).get("created") or created or 0
        out.append({"source": "opencode", "session": session, "ts": _iso(ms), "text": text})
    return out


USER_REQ_RE = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.S)


def read_antigravity(home: Path, notes: dict) -> list[dict]:
    files = glob.glob(str(home / ".gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl"))
    if not files:
        notes["antigravity"] = "no transcripts"
    out = []
    for f in files:
        conv = Path(f).parts[-4]
        for line in _lines(f):
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if d.get("source") != "USER_EXPLICIT" or d.get("type") != "USER_INPUT":
                continue
            content = d.get("content") or ""
            if not isinstance(content, str):
                content = json.dumps(content, ensure_ascii=False)
            for m in USER_REQ_RE.finditer(content):
                out.append({"source": "antigravity", "session": conv,
                            "ts": d.get("created_at", ""), "text": m.group(1)})
    return out

# ---------------------------------------------------------------- pipeline

def build(home: Path) -> tuple[list[dict], dict]:
    notes: dict = {}
    raw = read_codex(home, notes) + read_opencode(home, notes) + read_antigravity(home, notes)
    stats = collections.Counter()
    pii = collections.Counter()
    raw_by_src = collections.Counter(r["source"] for r in raw)
    seen = set()
    out = []
    for r in sorted(raw, key=lambda r: r["ts"]):
        if is_auto_generated(r["text"]):
            stats["auto_generated_dropped"] += 1
            continue
        text = clean(r["text"], stats)
        text = redact(text, pii)
        if len(text) < 2:
            stats["empty_dropped"] += 1
            continue
        if text in seen:
            stats["duplicate_dropped"] += 1
            continue
        seen.add(text)
        out.append({**r, "text": text})
    for i, r in enumerate(out):
        r["id"] = f"m{i:05d}"
    summary = {
        "raw_by_source": dict(raw_by_src),
        "kept_by_source": dict(collections.Counter(r["source"] for r in out)),
        "kept_chars": sum(len(r["text"]) for r in out),
        "kept_han": sum(len(HAN_RE.findall(r["text"])) for r in out),
        "sessions": len({(r["source"], r["session"]) for r in out}),
        "filters": dict(stats),
        "redactions": dict(pii),
        "notes": notes,
    }
    return out, summary


def write_checked(path: Path, rows: list[dict]) -> None:
    for r in rows:
        leaks = find_leaks(r["text"])
        if leaks:
            raise SystemExit(f"leak check failed for {r['id']}: {leaks}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        for r in rows:
            f.write(json.dumps({k: r[k] for k in ("id", "source", "session", "ts", "text")},
                               ensure_ascii=False) + "\n")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--home", type=Path, default=HOME)
    ap.add_argument("--out", type=Path, default=ROOT / "data/corpus.jsonl")
    ap.add_argument("--sample", type=int, default=0, help="print N random cleaned messages to stdout")
    args = ap.parse_args(argv)
    rows, summary = build(args.home)
    write_checked(args.out, rows)
    (args.out.parent / "corpus_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.sample:
        import random
        rnd = random.Random(0)
        for r in rnd.sample(rows, min(args.sample, len(rows))):
            print("-----", r["source"], r["ts"][:10])
            print(r["text"][:300])
    return 0


if __name__ == "__main__":
    sys.exit(main())
