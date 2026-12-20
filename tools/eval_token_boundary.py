#!/usr/bin/env python3
"""Diagnostic: split accuracy by whether the prefix cut falls on a model-token boundary.

When the cut lands inside a multi-character token (e.g. prefix ends with 「为什」 while the
tokenizer encodes 「为什么」 as one token), a plain left-to-right model almost never produces
the remainder. This measures how much that matters per model.

Reads results/<model>/cases_test_ctx.jsonl, writes results/token_boundary.json (aggregates only).
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from eval_run import Server  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def tokenize(port: int, text: str) -> list[dict]:
    req = urllib.request.Request(f"http://127.0.0.1:{port}/tokenize",
                                 data=json.dumps({"content": text, "with_pieces": True}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())["tokens"]


def boundaries(tokens: list[dict]) -> set[int]:
    """Byte offsets of token boundaries."""
    pos, out = 0, {0}
    for t in tokens:
        piece = t["piece"]
        pos += len(piece.encode("utf-8")) if isinstance(piece, str) else len(piece)
        out.add(pos)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--set", default="test")
    ap.add_argument("--models", nargs="*")
    args = ap.parse_args(argv)
    cfg = json.loads((ROOT / "eval/config.json").read_text())
    cases = {json.loads(l)["id"]: json.loads(l)
             for l in (ROOT / f"data/cases/{args.set}.jsonl").read_text().splitlines()}
    out = {}
    for m in cfg["models"]:
        if args.models and m["name"] not in args.models:
            continue
        res = ROOT / "results" / m["name"] / f"cases_{args.set}_ctx.jsonl"
        if not res.exists():
            continue
        rows = [json.loads(l) for l in res.read_text().splitlines()]
        stats = {"aligned": [0, 0, 0], "misaligned": [0, 0, 0]}
        with Server(ROOT / "models" / m["file"], cfg["server"]) as srv:
            for r in rows:
                c = cases[r["id"]]
                aligned = len(c["prefix"].encode("utf-8")) in boundaries(tokenize(srv.port, c["prefix"] + c["target"]))
                s = stats["aligned" if aligned else "misaligned"]
                s[0] += 1
                s[1] += r["hit2"]
                s[2] += r["saved"]
        out[m["name"]] = {k: {"n": n, "hit2_rate": h / n if n else 0.0, "saved_mean": sv / n if n else 0.0}
                          for k, (n, h, sv) in stats.items()}
        print(m["name"], json.dumps(out[m["name"]]), flush=True)
    (ROOT / "results/token_boundary.json").write_text(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
