#!/usr/bin/env python3
"""Strictly causal personal memory retrieval (L1) and personal n-gram/phrase memory (L2).

Provides `PersonalMemory` for cross-session sentence retrieval, personal character
2/3/4-gram continuation scoring, and exact prefix-suffix phrase candidates using
Python stdlib only. Enforces strict timestamp causality (`m["ts"] < case["ts"]`)
and message-ID exclusion (`m["id"] != case["msg_id"]`) with zero future leakage.
"""
from __future__ import annotations

import argparse
import bisect
import collections
import json
import math
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SENT_END_RE = re.compile(r"[。！？!?；;\n]")
PLACEHOLDER_RE = re.compile(r"<(?:KEY|ID|CARD|PHONE|EMAIL|URL|IP|SECRET)>")
HAN_RE = re.compile(r"[\u4e00-\u9fff]")
ASCII_ID_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-/]{1,}|[A-Za-z0-9]{2,}")
LIST_MARKER_RE = re.compile(r"^\s*(?:\d{1,3}[.)、]|[-*+•])\s*")
SUBSEC_RE = re.compile(r"[.,](\d+)")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
APP_NAMES = {"codex": "Codex", "antigravity": "Antigravity", "opencode": "OpenCode"}
MIN_RETRIEVE_BASE_SCORE = 3.0


def strip_list_marker(text: str) -> str:
    """Strip a single leading Markdown/numbered list marker (e.g. '1. ', '4. ', '- ')."""
    if not text:
        return ""
    return LIST_MARKER_RE.sub("", text, count=1)


def has_meaningful_prefix(prefix: str) -> bool:
    """True iff `prefix` (after stripping a leading list marker) has >=1 Han or >=2 alnum chars."""
    cleaned = strip_list_marker(prefix).strip()
    if not cleaned:
        return False
    if HAN_RE.search(cleaned):
        return True
    alnum_count = sum(1 for ch in cleaned if ch.isalnum())
    return alnum_count >= 2

FEAT_WEIGHTS = {
    "id": 2.4,
    "idp": 1.5,
    "c3": 1.45,
    "c2": 1.0,
}


def parse_ts_key(ts: str) -> tuple[int, int | str] | None:
    """Convert an ISO-8601 (or synthetic comparable) timestamp into a canonical order key.

    ISO-8601 strings are converted to exact integer UTC nanoseconds `(0, ns)` so
    equivalent instants across formats (e.g. `Z` vs `+00:00` vs `+08:00`) compare equal.
    Returns `None` if `ts` is empty or not a string.
    """
    if not ts or not isinstance(ts, str):
        return None
    s = ts.strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return (1, s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    whole_sec = int((dt.replace(microsecond=0) - EPOCH).total_seconds())
    m = SUBSEC_RE.search(s)
    ns_frac = int(m.group(1)[:9].ljust(9, "0")) if m else 0
    return (0, whole_sec * 1_000_000_000 + ns_frac)


def split_clean_sentences(text: str) -> list[str]:
    """Split message text on `[。！？!?；;\\n]` and drop empty or placeholder-bearing segments."""
    if not text:
        return []
    out: list[str] = []
    for seg in SENT_END_RE.split(text):
        s = seg.strip()
        if len(s) < 2 or PLACEHOLDER_RE.search(s):
            continue
        out.append(s)
    return out


def extract_features(text: str) -> collections.Counter[tuple[str, str]]:
    """Extract character 2-grams, character 3-grams, and ASCII identifier tokens."""
    counts: collections.Counter[tuple[str, str]] = collections.Counter()
    if not text:
        return counts
    for m in ASCII_ID_RE.finditer(text):
        tok = m.group(0).lower()
        counts[("id", tok)] += 1
        for part in re.split(r"[_\-./]+", tok):
            if len(part) >= 3 and part != tok:
                counts[("idp", part)] += 1
    s = re.sub(r"\s+", " ", text.strip()).lower()
    n = len(s)
    for i in range(n - 1):
        bg = s[i : i + 2]
        if HAN_RE.search(bg) or (bg[0].isalnum() and bg[1].isalnum()):
            counts[("c2", bg)] += 1
    for i in range(n - 2):
        tg = s[i : i + 3]
        if HAN_RE.search(tg):
            counts[("c3", tg)] += 1
    return counts


def _concise_snippet(text: str, prefix: str, cap: int) -> str:
    """Trim an overly long sentence to a clause-aligned snippet within `cap` chars."""
    if len(text) <= cap:
        return text
    if cap <= 0:
        return ""
    anchor = -1
    if len(prefix) >= 2:
        anchor = text.find(prefix)
        if anchor == -1:
            anchor = text.find(prefix[-2:])
    if anchor == -1:
        cut = text[:cap]
        for sep in ("，", ",", "、", "：", ":", " "):
            r = cut.rfind(sep)
            if r >= max(4, cap // 2):
                trimmed = cut[:r].strip(" ，,、：:")
                if len(trimmed) >= 2:
                    return trimmed
        return cut.strip()
    start = max(0, anchor - cap // 3)
    if start > 0:
        for sep in ("，", ",", "、", "：", ":", " "):
            f = text.find(sep, start, min(anchor, start + 20))
            if f != -1:
                start = f + 1
                break
    end = min(len(text), start + cap)
    snip = text[start:end].strip(" ，,、：:")
    return snip if len(snip) >= 2 else text[:cap].strip()


@dataclass(frozen=True, slots=True)
class _IndexedSentence:
    ts_key: tuple[int, int | str]
    msg_id: str
    raw_ts: str
    source: str
    session: str
    text: str
    norm_text: str
    msg_norm: str
    feat_set: frozenset[tuple[str, str]]
    msg_feat_set: frozenset[tuple[str, str]]
    doc_len: int


class PersonalMemory:
    """Strictly causal personal memory index over cleaned user corpus messages."""

    def __init__(self, corpus: list[dict]):
        raw_entries: list[tuple[tuple[int, int | str], str, int, _IndexedSentence, collections.Counter]] = []
        skipped_placeholders = 0

        for m_ord, m in enumerate(corpus or ()):
            if not isinstance(m, dict):
                continue
            ts_key = parse_ts_key(m.get("ts", ""))
            if ts_key is None:
                continue
            msg_id = str(m.get("id", ""))
            raw_ts = str(m.get("ts", ""))
            source = str(m.get("source", ""))
            session = str(m.get("session", ""))
            text = str(m.get("text", ""))
            msg_norm = re.sub(r"\s+", " ", text.replace("\n", " ")).strip()

            msg_sents: list[tuple[str, str, collections.Counter, int]] = []
            msg_union_feats: set[tuple[str, str]] = set()
            for seg in SENT_END_RE.split(text):
                st = seg.strip()
                if not st:
                    continue
                if PLACEHOLDER_RE.search(st):
                    skipped_placeholders += 1
                    continue
                st_clean = strip_list_marker(st).strip()
                if len(st_clean) < 2:
                    continue
                feats = extract_features(st_clean)
                dl = max(1, sum(feats.values()))
                norm_st = re.sub(r"\s+", " ", st_clean)
                msg_union_feats.update(feats.keys())
                msg_sents.append((st_clean, norm_st, feats, dl))

            frozen_msg_feats = frozenset(msg_union_feats)
            for st, norm_st, feats, dl in msg_sents:
                entry = _IndexedSentence(
                    ts_key=ts_key,
                    msg_id=msg_id,
                    raw_ts=raw_ts,
                    source=source,
                    session=session,
                    text=st,
                    norm_text=norm_st,
                    msg_norm=msg_norm,
                    feat_set=frozenset(feats.keys()),
                    msg_feat_set=frozen_msg_feats,
                    doc_len=dl,
                )
                raw_entries.append((ts_key, msg_id, m_ord, entry, feats))

        # Sort chronologically so any strict timestamp cutoff is a contiguous prefix [0 .. cutoff).
        raw_entries.sort(key=lambda r: (r[0][0], str(r[0][1]) if r[0][0] == 1 else r[0][1], r[1], r[2]))

        self.skipped_placeholder_sentences = skipped_placeholders
        self._sents: list[_IndexedSentence] = [r[3] for r in raw_entries]
        self._ts_keys: list[tuple[int, int | str]] = [r[0] for r in raw_entries]
        self._has_mixed_key_kinds = len({k[0] for k in self._ts_keys}) > 1

        # Cumulative token lengths for exact O(1) causal avgdl.
        self._prefix_dl: list[int] = [0]
        self._msg_to_idxs: dict[str, list[int]] = collections.defaultdict(list)

        # Feature inverted index (sorted by sentence index).
        postings_tmp: dict[tuple[str, str], list[tuple[int, int]]] = collections.defaultdict(list)
        # Exact 2-char substring posting list for fast prefix scanning.
        raw_bg_tmp: dict[str, list[int]] = collections.defaultdict(list)
        # Character 2/3/4-gram statistics for L2 ngram_bonus.
        ngram_tmp: dict[str, list[tuple[int, int]]] = collections.defaultdict(list)

        for idx, (_, msg_id, _, sent, feats) in enumerate(raw_entries):
            self._prefix_dl.append(self._prefix_dl[-1] + sent.doc_len)
            if msg_id:
                self._msg_to_idxs[msg_id].append(idx)
            for feat, tf in feats.items():
                postings_tmp[feat].append((idx, tf))

            st = sent.text
            seen_bg: set[str] = set()
            for i in range(len(st) - 1):
                bg = st[i : i + 2]
                if bg not in seen_bg:
                    seen_bg.add(bg)
                    raw_bg_tmp[bg].append(idx)

            ns = sent.norm_text
            ns_len = len(ns)
            for n in (2, 3, 4):
                if ns_len < n:
                    continue
                ng_counts = collections.Counter(ns[i : i + n] for i in range(ns_len - n + 1))
                for g, tf in ng_counts.items():
                    ngram_tmp[g].append((idx, tf))

        self._postings: dict[tuple[str, str], list[tuple[int, int]]] = dict(postings_tmp)
        self._postings_idx: dict[tuple[str, str], list[int]] = {
            f: [p[0] for p in plist] for f, plist in self._postings.items()
        }
        self._raw_bg_postings: dict[str, list[int]] = dict(raw_bg_tmp)

        self._ngram_sidxs: dict[str, list[int]] = {}
        self._ngram_tfs: dict[str, list[int]] = {}
        self._ngram_cum_tf: dict[str, list[int]] = {}
        for g, plist in ngram_tmp.items():
            sidxs = [p[0] for p in plist]
            tfs = [p[1] for p in plist]
            cum = [0]
            for tf in tfs:
                cum.append(cum[-1] + tf)
            self._ngram_sidxs[g] = sidxs
            self._ngram_tfs[g] = tfs
            self._ngram_cum_tf[g] = cum
        self._published_count: int = len(self._sents)

    @property
    def sentence_count(self) -> int:
        return self._published_count

    def append_record(self, rec: dict) -> int:
        """Incrementally append one chronological record in O(len(text)) without rebuilding the index.

        Returns the number of newly indexed sentences. Returns -1 if `ts_key` is out of order
        relative to the existing tail (caller should rebuild cleanly to preserve causal sort).
        """
        if not isinstance(rec, dict):
            return 0
        ts_key = parse_ts_key(rec.get("ts", ""))
        if ts_key is None:
            return 0
        if self._ts_keys:
            last_k = self._ts_keys[-1]
            cur_sort = (ts_key[0], str(ts_key[1]) if ts_key[0] == 1 else ts_key[1])
            last_sort = (last_k[0], str(last_k[1]) if last_k[0] == 1 else last_k[1])
            if cur_sort < last_sort:
                return -1

        msg_id = str(rec.get("id", ""))
        raw_ts = str(rec.get("ts", ""))
        source = str(rec.get("source", ""))
        session = str(rec.get("session", ""))
        text = str(rec.get("text", ""))
        msg_norm = re.sub(r"\s+", " ", text.replace("\n", " ")).strip()

        msg_sents: list[tuple[str, str, collections.Counter, int]] = []
        msg_union_feats: set[tuple[str, str]] = set()
        for seg in SENT_END_RE.split(text):
            st = seg.strip()
            if not st:
                continue
            if PLACEHOLDER_RE.search(st):
                self.skipped_placeholder_sentences += 1
                continue
            st_clean = strip_list_marker(st).strip()
            if len(st_clean) < 2:
                continue
            feats = extract_features(st_clean)
            dl = max(1, sum(feats.values()))
            norm_st = re.sub(r"\s+", " ", st_clean)
            msg_union_feats.update(feats.keys())
            msg_sents.append((st_clean, norm_st, feats, dl))

        if not msg_sents:
            return 0

        frozen_msg_feats = frozenset(msg_union_feats)
        added = 0
        for st, norm_st, feats, dl in msg_sents:
            idx = len(self._sents)
            entry = _IndexedSentence(
                ts_key=ts_key,
                msg_id=msg_id,
                raw_ts=raw_ts,
                source=source,
                session=session,
                text=st,
                norm_text=norm_st,
                msg_norm=msg_norm,
                feat_set=frozenset(feats.keys()),
                msg_feat_set=frozen_msg_feats,
                doc_len=dl,
            )
            if self._ts_keys and self._ts_keys[-1][0] != ts_key[0]:
                self._has_mixed_key_kinds = True
            self._sents.append(entry)
            self._ts_keys.append(ts_key)
            self._prefix_dl.append(self._prefix_dl[-1] + dl)
            if msg_id:
                self._msg_to_idxs[msg_id].append(idx)

            for feat, tf in feats.items():
                plist = self._postings.get(feat)
                if plist is None:
                    self._postings[feat] = [(idx, tf)]
                    self._postings_idx[feat] = [idx]
                else:
                    plist.append((idx, tf))
                    self._postings_idx[feat].append(idx)

            seen_bg: set[str] = set()
            for i in range(len(st) - 1):
                bg = st[i : i + 2]
                if bg not in seen_bg:
                    seen_bg.add(bg)
                    rplist = self._raw_bg_postings.get(bg)
                    if rplist is None:
                        self._raw_bg_postings[bg] = [idx]
                    else:
                        rplist.append(idx)

            ns_len = len(norm_st)
            for n in (2, 3, 4):
                if ns_len < n:
                    continue
                ng_counts = collections.Counter(norm_st[i : i + n] for i in range(ns_len - n + 1))
                for g, tf in ng_counts.items():
                    sidxs = self._ngram_sidxs.get(g)
                    if sidxs is None:
                        self._ngram_tfs[g] = [tf]
                        self._ngram_cum_tf[g] = [0, tf]
                        self._ngram_sidxs[g] = [idx]
                    else:
                        self._ngram_tfs[g].append(tf)
                        self._ngram_cum_tf[g].append(self._ngram_cum_tf[g][-1] + tf)
                        sidxs.append(idx)
            added += 1
        # Publish new upper bound strictly LAST so concurrent lock-free readers never observe partial state.
        self._published_count = len(self._sents)
        return added

    def _causal_window(self, case: dict) -> tuple[int, int, list[int], set[int]]:
        """Return `(lo, cutoff, excluded_sorted, excluded_set)` for strict causality.

        Every sentence index `i` in `[lo, cutoff)` with `i not in excluded_set` strictly
        satisfies `m["ts"] < case["ts"]` AND `m["id"] != case["msg_id"]`.
        """
        n_pub = self._published_count
        if n_pub <= 0 or not isinstance(case, dict):
            return 0, 0, [], set()
        case_key = parse_ts_key(case.get("ts", ""))
        if case_key is None:
            return 0, 0, [], set()

        if not self._has_mixed_key_kinds:
            if self._ts_keys[0][0] != case_key[0]:
                return 0, 0, [], set()
            lo = 0
            cutoff = bisect.bisect_left(self._ts_keys, case_key, lo=0, hi=n_pub)
        else:
            # Only compare timestamps of matching representation class (0=ISO, 1=synthetic).
            lo = 0
            while lo < n_pub and self._ts_keys[lo][0] < case_key[0]:
                lo += 1
            hi_kind = lo
            while hi_kind < n_pub and self._ts_keys[hi_kind][0] == case_key[0]:
                hi_kind += 1
            cutoff = bisect.bisect_left(self._ts_keys, case_key, lo=lo, hi=hi_kind)

        if cutoff <= lo:
            return lo, lo, [], set()

        cmid = str(case.get("msg_id", ""))
        c_sess = str(case.get("session", ""))
        c_src = str(case.get("source", ""))
        c_raw_ts = str(case.get("ts", ""))

        excluded: list[int] = []
        if cmid and cmid in self._msg_to_idxs:
            for idx in self._msg_to_idxs[cmid]:
                if lo <= idx < cutoff:
                    excluded.append(idx)

        # Defensive guard: never allow any same-session message with raw_ts >= case["ts"]
        # or non-strictly-earlier ts_key.
        if c_sess:
            for idx in range(lo, cutoff):
                s = self._sents[idx]
                if s.session == c_sess and (not c_src or s.source == c_src):
                    if not (s.ts_key < case_key):
                        excluded.append(idx)
                    elif case_key[0] == 1 and c_raw_ts and s.raw_ts >= c_raw_ts:
                        excluded.append(idx)

        if excluded:
            excluded = sorted(set(excluded))
            return lo, cutoff, excluded, set(excluded)
        return lo, cutoff, [], set()

    def retrieve(self, case: dict, top_k: int = 4, max_chars: int = 320) -> list[str]:
        """Retrieve up to `top_k` relevant, strictly causal past user snippets (total <= `max_chars`)."""
        if top_k <= 0 or max_chars <= 0:
            return []
        lo, cutoff, excluded, excluded_set = self._causal_window(case)
        causal_n = (cutoff - lo) - len(excluded)
        if causal_n <= 0:
            return []

        excluded_dl = sum(self._sents[i].doc_len for i in excluded)
        total_dl = (self._prefix_dl[cutoff] - self._prefix_dl[lo]) - excluded_dl
        avgdl = max(1.0, total_dl / causal_n)

        raw_prefix = str(case.get("prefix", ""))
        prefix = strip_list_marker(raw_prefix)
        prefix_ok = has_meaningful_prefix(raw_prefix)
        in_msg = "\n".join(strip_list_marker(line) for line in str(case.get("in_msg", "")).splitlines())
        raw_suffix = str(case.get("suffix", "") or "")
        suffix_clean = "\n".join(strip_list_marker(line) for line in raw_suffix.splitlines()) if raw_suffix else ""
        history = [
            "\n".join(strip_list_marker(line) for line in str(h).splitlines())
            for h in (case.get("history") or ())
            if h
        ]

        # Build region-normalized query weights over (in_msg, prefix, suffix, history[-1:]).
        q_weights: dict[tuple[str, str], float] = collections.defaultdict(float)
        regions = [(in_msg, 2.2), (" ".join(history[-1:]), 1.6)]
        if suffix_clean.strip():
            regions.append((suffix_clean, 1.4))
        if prefix_ok:
            regions.insert(0, (prefix, 3.2))
        for region_text, region_w in regions:
            rf = extract_features(region_text)
            if not rf:
                continue
            norm = math.sqrt(sum(v * v for v in rf.values()))
            for feat, tf in rf.items():
                q_weights[feat] += region_w * (tf / norm)

        scores: dict[int, float] = collections.defaultdict(float)
        for feat, qw in q_weights.items():
            pidx = self._postings_idx.get(feat)
            if not pidx:
                continue
            p_lo = bisect.bisect_left(pidx, lo) if lo > 0 else 0
            p_hi = bisect.bisect_left(pidx, cutoff, lo=p_lo)
            if p_hi <= p_lo:
                continue
            plist = self._postings[feat]
            df = p_hi - p_lo
            if excluded_set:
                for j in range(p_lo, p_hi):
                    if plist[j][0] in excluded_set:
                        df -= 1
            if df <= 0:
                continue
            idf = math.log(1.0 + (causal_n - df + 0.5) / (df + 0.5))
            fw = qw * FEAT_WEIGHTS[feat[0]] * idf
            for j in range(p_lo, p_hi):
                sidx, tf = plist[j]
                if sidx in excluded_set:
                    continue
                dl = self._sents[sidx].doc_len
                tf_norm = (tf * 2.2) / (tf + 1.2 * (0.25 + 0.75 * (dl / avgdl)))
                scores[sidx] += fw * tf_norm

        # Strong bonus for past sentences containing `prefix` or `prefix[-2:]` (or `prefix[-3:]`).
        # Skip entirely when stripped prefix is bare list marker / punctuation / too short.
        p2 = prefix[-2:] if (prefix_ok and len(prefix) >= 2) else ""
        p3 = prefix[-3:] if (prefix_ok and len(prefix) >= 3) else ""
        if p2:
            rplist = self._raw_bg_postings.get(p2)
            if rplist:
                r_lo = bisect.bisect_left(rplist, lo) if lo > 0 else 0
                r_hi = bisect.bisect_left(rplist, cutoff, lo=r_lo)
                r_df = r_hi - r_lo
                if excluded_set:
                    for j in range(r_lo, r_hi):
                        if rplist[j] in excluded_set:
                            r_df -= 1
                if r_df > 0:
                    p2_idf = math.log(1.0 + (causal_n + 0.5) / (r_df + 0.5))
                    for j in range(r_lo, r_hi):
                        sidx = rplist[j]
                        if sidx in excluded_set:
                            continue
                        st = self._sents[sidx].text
                        pos = st.find(prefix)
                        if pos != -1:
                            rem = len(st) - (pos + len(prefix))
                            scores[sidx] += (4.5 + 1.5 * p2_idf + 0.5 * min(len(prefix), 6)) if rem >= 2 else 1.8
                        elif p3 and (pos3 := st.find(p3)) != -1:
                            rem = len(st) - (pos3 + 3)
                            scores[sidx] += (2.8 + 1.0 * p2_idf) if rem >= 2 else 1.2
                        else:
                            pos2 = st.find(p2)
                            rem = len(st) - (pos2 + 2)
                            scores[sidx] += (1.5 + 0.7 * p2_idf) if rem >= 2 else 0.6
        elif prefix_ok and len(prefix) == 1:
            for sidx in range(lo, cutoff):
                if sidx in excluded_set:
                    continue
                st = self._sents[sidx].text
                pos = st.find(prefix)
                if pos != -1:
                    rem = len(st) - (pos + 1)
                    scores[sidx] += 2.0 if rem >= 2 else 0.8

        if not scores:
            return []

        # Exclude messages/sentences already in case["history"] to avoid prompt duplication.
        hist_norm_list = [re.sub(r"\s+", " ", h.replace("\n", " ")).strip() for h in history]
        hist_norm_set = set(hist_norm_list)
        c_src = str(case.get("source", ""))
        c_sess = str(case.get("session", ""))

        ranked: list[tuple[float, int, str]] = []
        for sidx, base_score in scores.items():
            # Minimum topical relevance floor: avoid injecting unrelated sentences that only
            # share generic single chars or weak background 2-grams.
            if base_score < MIN_RETRIEVE_BASE_SCORE:
                continue
            sent = self._sents[sidx]
            if hist_norm_set:
                if sent.msg_norm in hist_norm_set or sent.norm_text in hist_norm_set:
                    continue
                if any(sent.norm_text in h for h in hist_norm_list):
                    continue
            causal_rank = (sidx - lo + 1) - (bisect.bisect_left(excluded, sidx) if excluded else 0)
            recency_bonus = 0.30 * (causal_rank / causal_n)
            source_bonus = 0.0
            if c_src and sent.source == c_src:
                source_bonus += 0.45
                if c_sess and sent.session == c_sess:
                    source_bonus += 1.0
            ranked.append((base_score + source_bonus + recency_bonus, causal_rank, sent.text))

        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)

        results: list[str] = []
        seen_norm: set[str] = set()
        used_chars = 0
        per_cap = max_chars if top_k == 1 else max(90, max_chars // 2)

        for _, _, raw_text in ranked:
            if len(results) >= top_k:
                break
            rem_budget = max_chars - used_chars
            if rem_budget < 2:
                break
            if len(raw_text) > min(per_cap, rem_budget) and rem_budget < 8:
                continue
            snip = _concise_snippet(raw_text, prefix, min(per_cap, rem_budget))
            if len(snip) < 2 or len(snip) > rem_budget:
                continue
            snip_norm = re.sub(r"\s+", " ", snip).strip()
            if snip_norm in seen_norm or any(snip_norm in prev for prev in seen_norm):
                continue
            if hist_norm_list and any(snip_norm in h for h in hist_norm_list):
                continue
            seen_norm.add(snip_norm)
            results.append(snip)
            used_chars += len(snip)

        return results

    def _causal_ngram_counts(
        self, gram: str, lo: int, cutoff: int, excluded_set: set[int]
    ) -> tuple[int, int]:
        """Return `(total_tf, doc_freq)` for `gram` strictly within causal window."""
        sidxs = self._ngram_sidxs.get(gram)
        if not sidxs:
            return 0, 0
        p_lo = bisect.bisect_left(sidxs, lo) if lo > 0 else 0
        p_hi = bisect.bisect_left(sidxs, cutoff, lo=p_lo)
        if p_hi <= p_lo:
            return 0, 0
        cum = self._ngram_cum_tf[gram]
        tf = cum[p_hi] - cum[p_lo]
        df = p_hi - p_lo
        if excluded_set:
            tfs = self._ngram_tfs[gram]
            for j in range(p_lo, p_hi):
                if sidxs[j] in excluded_set:
                    tf -= tfs[j]
                    df -= 1
        return tf, df

    def ngram_bonus(self, case: dict, continuation: str) -> float:
        """Score in `[0.0, 1.0]` measuring personal 2/3/4-gram and join-boundary phrase match."""
        if not continuation:
            return 0.0
        cont = SENT_END_RE.split(continuation, 1)[0]
        if not cont or not cont.strip() or PLACEHOLDER_RE.search(cont):
            return 0.0

        lo, cutoff, _, excluded_set = self._causal_window(case)
        causal_n = (cutoff - lo) - len(excluded_set)
        if causal_n <= 0:
            return 0.0

        prefix = strip_list_marker(str(case.get("prefix", "")))
        p_norm = re.sub(r"\s+", " ", prefix)
        c_norm = re.sub(r"\s+", " ", cont[:20])
        if not c_norm:
            return 0.0

        denom_log = math.log(causal_n + 2.0)

        def gram_score(g: str, n: int) -> float:
            tf, df = self._causal_ngram_counts(g, lo, cutoff, excluded_set)
            if tf <= 0 or df <= 0:
                return 0.0
            idf_norm = min(1.0, math.log(1.0 + (causal_n + 1.0) / (df + 0.5)) / denom_log)
            freq_sat = 1.0 - math.exp(-0.65 * tf)
            spec_floor = 0.25 if n == 2 else (0.55 if n == 3 else 0.75)
            return freq_sat * (spec_floor + (1.0 - spec_floor) * idf_norm)

        # 1. Join-boundary score across `prefix[-3:] + continuation[:4]`.
        p_tail = p_norm[-3:]
        c_head = c_norm[:4]
        join_s = p_tail + c_head
        plen = len(p_tail)
        boundary_score = 0.0
        if plen > 0 and c_head:
            b_wsum = 0.0
            b_wtot = 0.0
            for n, nw in ((4, 0.50), (3, 0.35), (2, 0.15)):
                g_lo = max(0, plen - n + 1)
                g_hi = min(plen, len(join_s) - n + 1)
                if g_lo < g_hi:
                    vals = [gram_score(join_s[i : i + n], n) for i in range(g_lo, g_hi)]
                    b_wsum += nw * (sum(vals) / len(vals))
                    b_wtot += nw
            if b_wtot > 0.0:
                boundary_score = b_wsum / b_wtot

        # 2. Exact phrase-suffix match score after `prefix` (or `prefix[-4:]`).
        phrase_score = 0.0
        probe_p = prefix[-4:] if len(prefix) >= 4 else prefix
        if len(probe_p) >= 2:
            rplist = self._raw_bg_postings.get(probe_p[-2:])
            if rplist:
                r_lo = bisect.bisect_left(rplist, lo) if lo > 0 else 0
                r_hi = bisect.bisect_left(rplist, cutoff, lo=r_lo)
                best_k = 0
                match_cnt = 0
                full_p_bonus = 0.0
                cont_cap = cont[:16]
                for j in range(r_lo, r_hi):
                    sidx = rplist[j]
                    if sidx in excluded_set:
                        continue
                    st = self._sents[sidx].text
                    search_at = 0
                    while True:
                        pos = st.find(probe_p, search_at)
                        if pos == -1:
                            break
                        search_at = pos + 1
                        suf = st[pos + len(probe_p) :]
                        k = 0
                        for a, b in zip(suf, cont_cap):
                            if a != b:
                                break
                            k += 1
                        if k >= 1:
                            if k >= 2:
                                match_cnt += 1
                            if k > best_k:
                                best_k = k
                            if len(prefix) > len(probe_p) and k >= 2:
                                full_start = pos - (len(prefix) - len(probe_p))
                                if full_start >= 0 and st[full_start : pos + len(probe_p)] == prefix:
                                    full_p_bonus = 0.15
                if best_k >= 1:
                    len_sat = min(1.0, best_k / 6.0)
                    cnt_sat = (1.0 - math.exp(-0.70 * max(1, match_cnt))) if best_k >= 2 else 0.35
                    phrase_score = min(
                        1.0, len_sat * cnt_sat + (full_p_bonus if best_k >= 2 else 0.0)
                    )

        # 3. Body 2/3/4-gram match across `prefix[-3:] + continuation[:20]`.
        full_s = p_tail + c_norm
        i_wsum = 0.0
        i_wtot = 0.0
        for n, nw in ((4, 0.45), (3, 0.35), (2, 0.20)):
            if len(full_s) >= n:
                vals = [gram_score(full_s[i : i + n], n) for i in range(len(full_s) - n + 1)]
                i_wsum += nw * (sum(vals) / len(vals))
                i_wtot += nw
        body_score = (i_wsum / i_wtot) if i_wtot > 0.0 else 0.0

        if plen > 0:
            total = 0.42 * boundary_score + 0.36 * phrase_score + 0.22 * body_score
        else:
            total = body_score
        return max(0.0, min(1.0, total))

    def right_ngram_bonus(self, case: dict, continuation: str, line_suffix: str) -> float:
        """Fast causal right-boundary n-gram join score in [0.0, 1.0] bridging `cand[-2:] + line_suffix[:3]`."""
        cand = str(continuation or "").strip()
        suf = str(line_suffix or "").lstrip()
        if not cand or not suf:
            return 0.0
        lo, cutoff, excluded, excluded_set = self._causal_window(case)
        if (cutoff - lo) - len(excluded) <= 0:
            return 0.0
        left_tail = cand[-2:]
        right_head = suf[:3]
        bridge = left_tail + right_head
        if len(bridge) < 2:
            return 0.0
        left_len = len(left_tail)
        c_src = str(case.get("source", ""))

        def gram_score(g: str, n: int) -> float:
            tf, df = self._causal_ngram_counts(g, lo, cutoff, excluded_set)
            if tf <= 0 or df <= 0:
                return 0.0
            sat = 1.0 - math.exp(-0.75 * tf)
            if n == 4:
                return sat
            if n == 3:
                return 0.85 * sat
            return 0.55 * sat

        w_sum = 0.0
        w_tot = 0.0
        for n, nw in ((4, 0.45), (3, 0.35), (2, 0.20)):
            if len(bridge) < n:
                continue
            vals: list[float] = []
            for start in range(len(bridge) - n + 1):
                end = start + n
                # Only count n-grams that strictly bridge across the cand | line_suffix boundary!
                if start < left_len < end:
                    vals.append(gram_score(bridge[start:end], n))
            if vals:
                w_sum += nw * max(vals)
                w_tot += nw
        if w_tot <= 0.0:
            return 0.0
        return max(0.0, min(1.0, w_sum / w_tot))

    def prefix_memory_candidates(
        self, case: dict, max_cands: int = 3
    ) -> list[tuple[str, float]]:
        """Extract up to `max_cands` `(continuation, confidence)` pairs from causal prefix matches."""
        if max_cands <= 0:
            return []
        lo, cutoff, excluded, excluded_set = self._causal_window(case)
        causal_n = (cutoff - lo) - len(excluded)
        if causal_n <= 0:
            return []

        raw_prefix = str(case.get("prefix", ""))
        if not has_meaningful_prefix(raw_prefix):
            return []
        prefix = strip_list_marker(raw_prefix)
        if not prefix:
            return []

        in_msg = str(case.get("in_msg", ""))
        history = [str(h) for h in (case.get("history") or ()) if h]
        ctx_feats = set(extract_features(in_msg + " " + " ".join(history[-1:])).keys())
        c_src = str(case.get("source", ""))
        c_sess = str(case.get("session", ""))

        probes: list[tuple[str, float]] = [(prefix, 1.0)]
        if len(prefix) > 3:
            probes.append((prefix[-3:], 0.72))

        # The existing length factor reaches full weight at five characters.
        # Require two independent messages before discounting generic matches
        # such as 整理好 shared by otherwise unrelated tasks.
        raw_suffix = str(case.get("suffix", "") or "")
        line_suf = raw_suffix.split("\r", 1)[0].split("\n", 1)[0].strip() if raw_suffix else ""
        specific_tail = prefix[-5:] if len(prefix) >= 5 and not line_suf else ""
        exact_messages: set[str] = set()
        cand_stats: dict[str, dict[str, float]] = {}
        total_weighted_occ = 0.0
        head2_counts: collections.Counter[str] = collections.Counter()

        for probe, pw in probes:
            if len(probe) >= 2:
                rplist = self._raw_bg_postings.get(probe[-2:])
                if not rplist:
                    continue
                r_lo = bisect.bisect_left(rplist, lo) if lo > 0 else 0
                r_hi = bisect.bisect_left(rplist, cutoff, lo=r_lo)
                candidate_sidxs = (rplist[j] for j in range(r_lo, r_hi))
            else:
                candidate_sidxs = range(lo, cutoff)

            for sidx in candidate_sidxs:
                if sidx in excluded_set:
                    continue
                sent = self._sents[sidx]
                st = sent.text
                search_at = 0
                while True:
                    pos = st.find(probe, search_at)
                    if pos == -1:
                        break
                    search_at = pos + 1
                    end = pos + len(probe)
                    # Avoid double-counting positions already matched by full `prefix`.
                    if pw < 1.0:
                        if st.endswith(prefix, 0, end):
                            continue
                        # Keep longer near-matches and all genuine alternatives
                        # for the decoder's normal disagreement check.
                        if len(exact_messages) >= 2 and not st.endswith(specific_tail, 0, end):
                            continue
                    raw_suf = st[end : end + 20].rstrip()
                    if len(raw_suf.strip()) < 2:
                        continue
                    if specific_tail and pw == 1.0 and sent.msg_id and len(exact_messages) < 2:
                        exact_messages.add(sent.msg_id)

                    left_match = 0.0
                    if pos > 0 and in_msg:
                        in_tail = in_msg[-6:]
                        st_left = st[max(0, pos - 6) : pos]
                        k = 0
                        for a, b in zip(reversed(in_tail), reversed(st_left)):
                            if a != b:
                                break
                            k += 1
                        left_match = min(1.0, k / 3.0)

                    causal_rank = (sidx - lo + 1) - (
                        bisect.bisect_left(excluded, sidx) if excluded else 0
                    )
                    recency = causal_rank / causal_n
                    mfeats = sent.msg_feat_set or sent.feat_set
                    if ctx_feats and mfeats:
                        ctx_ov = len(ctx_feats & mfeats) / math.sqrt(
                            len(ctx_feats) * len(mfeats)
                        )
                    else:
                        ctx_ov = 0.0
                    same_sess = (
                        1.0
                        if (c_sess and sent.session == c_sess and (not c_src or sent.source == c_src))
                        else 0.0
                    )
                    same_src = 1.0 if (c_src and sent.source == c_src) else 0.0

                    occ_w = pw * (
                        1.0
                        + 2.2 * ctx_ov
                        + 1.2 * left_match
                        + 1.0 * same_sess
                        + 0.25 * same_src
                        + 0.35 * recency
                    )
                    total_weighted_occ += pw
                    h2_key = raw_suf.lstrip()[:2] or raw_suf[:2]
                    head2_counts[h2_key] += pw
                    matched_plen = float(len(probe) if pw == 1.0 else 3)

                    entry = cand_stats.get(raw_suf)
                    if entry is None:
                        cand_stats[raw_suf] = {
                            "w_sum": occ_w,
                            "freq": pw,
                            "max_ctx": ctx_ov,
                            "max_left": left_match,
                            "max_sess": same_sess,
                            "max_plen": matched_plen,
                            "max_rank": float(causal_rank),
                        }
                    else:
                        entry["w_sum"] += occ_w
                        entry["freq"] += pw
                        if ctx_ov > entry["max_ctx"]:
                            entry["max_ctx"] = ctx_ov
                        if left_match > entry["max_left"]:
                            entry["max_left"] = left_match
                        if same_sess > entry["max_sess"]:
                            entry["max_sess"] = same_sess
                        if matched_plen > entry["max_plen"]:
                            entry["max_plen"] = matched_plen
                        if causal_rank > entry["max_rank"]:
                            entry["max_rank"] = float(causal_rank)

        if not cand_stats:
            out_ranked: list[tuple[str, float]] = []
        else:
            ranked: list[tuple[float, float, float, str]] = []
            items = list(cand_stats.items())
            # O(M * max_tail_len) prefix-table accumulation replacing the old O(M^2) pairwise loop.
            # Every proper prefix `suf[:k]` (1 <= k < len(suf)) gets supported by `suf`'s stats.
            proper_ext_freq: dict[str, float] = collections.defaultdict(float)
            proper_ext_w: dict[str, float] = collections.defaultdict(float)
            for suf, d in items:
                s_freq = d["freq"]
                s_w = d["w_sum"]
                for k in range(1, len(suf)):
                    pfx = suf[:k]
                    if pfx in cand_stats:
                        proper_ext_freq[pfx] += s_freq
                        proper_ext_w[pfx] += s_w

            for suf, d in items:
                sub_freq = d["freq"] + proper_ext_freq.get(suf, 0.0)
                sub_w_bonus = 0.85 * proper_ext_w.get(suf, 0.0)

                h2_key = suf.lstrip()[:2] or suf[:2]
                h2_total = head2_counts[h2_key]
                h2_bonus = 0.25 * max(0.0, h2_total - sub_freq)
                raw_rank = d["w_sum"] + sub_w_bonus + h2_bonus

                eff_freq = 0.65 * sub_freq + 0.35 * h2_total
                cond_prob = eff_freq / (total_weighted_occ + 2.0)
                len_factor = min(1.0, max(0.15, (d["max_plen"] - 1.0) / 4.0))
                freq_factor = 1.0 - math.exp(-0.60 * eff_freq)
                conf = (
                    0.38 * cond_prob
                    + 0.22 * len_factor * freq_factor
                    + 0.20 * d["max_ctx"]
                    + 0.08 * d["max_left"]
                    + 0.12 * d["max_sess"]
                )
                conf = max(0.01, min(1.0, conf))
                ranked.append((raw_rank, conf, d["max_rank"], suf))

            ranked.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
            out_ranked = [(suf, conf) for _, conf, _, suf in ranked[:max_cands]]

        # Causal gap phrase memory: if a historical sentence contains `prefix[-2:] + <gap 1..12> + line_suffix[:2]`,
        # extract exact `<gap>` as a high-confidence mid-sentence insertion candidate.
        if len(prefix) >= 2 and len(line_suf) >= 2:
            l_anchor = prefix[-2:]
            r_anchor = line_suf[:2]
            rplist = self._raw_bg_postings.get(l_anchor)
            if rplist:
                r_lo = bisect.bisect_left(rplist, lo) if lo > 0 else 0
                r_hi = bisect.bisect_left(rplist, cutoff, lo=r_lo)
                gap_counts: collections.Counter[str] = collections.Counter()
                for j in range(r_lo, r_hi):
                    sidx = rplist[j]
                    if sidx in excluded_set:
                        continue
                    st = self._sents[sidx].text
                    pos = st.find(l_anchor)
                    while pos != -1:
                        g_start = pos + len(l_anchor)
                        g_end = st.find(r_anchor, g_start + 1, g_start + 14)
                        if g_end != -1:
                            gap = st[g_start:g_end]
                            if 1 <= len(gap) <= 12 and "\n" not in gap and "\r" not in gap and gap.strip():
                                w = 1.0
                                if pos > 0 and len(prefix) >= 3 and st[pos - 1 : g_start] == prefix[-3:]:
                                    w += 0.5
                                if g_end + 3 <= len(st) and len(line_suf) >= 3 and st[g_end : g_end + 3] == line_suf[:3]:
                                    w += 0.5
                                gap_counts[gap] += w
                        pos = st.find(l_anchor, pos + 1)
                if gap_counts:
                    gap_cands: list[tuple[str, float]] = []
                    for gap, gw in gap_counts.most_common(max_cands):
                        conf = max(0.55, min(0.95, 0.58 + 0.14 * gw))
                        gap_cands.append((gap, conf))
                    seen_g = {g for g, _ in gap_cands}
                    merged = gap_cands + [(s, c) for s, c in out_ranked if s not in seen_g]
                    return merged[:max_cands]

        return out_ranked

    @staticmethod
    def build_l1_prompt(case: dict, examples: list[str]) -> str:
        """Build Base-model continuation prompt placing retrieved L1 examples before history.

        Falls back to exact `eval_run.build_prompt(case, "ctx")` format when `examples` is empty.
        """
        app = case.get("app") or APP_NAMES.get(str(case.get("source", "")), str(case.get("source", "")))
        history = case.get("history") or []
        in_msg = case.get("in_msg", "")
        prefix = case.get("prefix", "")

        clean_examples = [
            re.sub(r"\s+", " ", str(ex).replace("\n", " ")).strip()
            for ex in (examples or ())
            if ex and str(ex).strip()
        ]
        if not clean_examples:
            lines = [f"以下是我在{app}里给 AI 助手发的消息。"]
            lines += [f"我：{h}" for h in history]
            lines.append(f"我：{in_msg}{prefix}")
            return "\n".join(lines)

        lines = [f"以下是我在{app}里发过的相关历史原话："]
        lines += [f"我：{ex}" for ex in clean_examples]
        lines.append("以下是当前对话我刚发的消息：")
        lines += [f"我：{h}" for h in history]
        lines.append(f"我：{in_msg}{prefix}")
        return "\n".join(lines)


# Module-level convenience alias so both `pm.build_l1_prompt(...)` and
# `retriever.build_l1_prompt(...)` work seamlessly.
build_l1_prompt = PersonalMemory.build_l1_prompt


def _benchmark_cli(corpus_path: Path, cases_path: Path) -> dict:
    """Run aggregate offline diagnostics (no raw user text emitted)."""
    corpus = [json.loads(line) for line in corpus_path.read_text().splitlines() if line.strip()]
    cases = [json.loads(line) for line in cases_path.read_text().splitlines() if line.strip()]

    t_init0 = time.perf_counter()
    pm = PersonalMemory(corpus)
    init_ms = (time.perf_counter() - t_init0) * 1000.0

    retrieve_times: list[float] = []
    prefix_times: list[float] = []
    ngram_times: list[float] = []

    non_empty_l1 = 0
    total_l1_examples = 0
    total_l1_chars = 0
    l1_bridge_hits = 0

    has_prefix_cands = 0
    prefix_top1_hit2 = 0
    prefix_top3_hit2 = 0

    for c in cases:
        t0 = time.perf_counter()
        exs = pm.retrieve(c, top_k=4, max_chars=320)
        retrieve_times.append((time.perf_counter() - t0) * 1000.0)

        t1 = time.perf_counter()
        cands = pm.prefix_memory_candidates(c, max_cands=3)
        prefix_times.append((time.perf_counter() - t1) * 1000.0)

        probe_cont = cands[0][0] if cands else c.get("target", "")[:6]
        t2 = time.perf_counter()
        _ = pm.ngram_bonus(c, probe_cont)
        ngram_times.append((time.perf_counter() - t2) * 1000.0)

        target = c.get("target", "")
        need = min(2, len(target))
        if exs:
            non_empty_l1 += 1
            total_l1_examples += len(exs)
            total_l1_chars += sum(len(x) for x in exs)
            bridge = c.get("prefix", "")[-2:] + target[:need]
            if need > 0 and any(bridge in x for x in exs):
                l1_bridge_hits += 1

        if cands:
            has_prefix_cands += 1
            if need > 0 and cands[0][0][:need] == target[:need]:
                prefix_top1_hit2 += 1
            if need > 0 and any(s[:need] == target[:need] for s, _ in cands):
                prefix_top3_hit2 += 1

    def _p(xs: list[float], q: float) -> float:
        if not xs:
            return 0.0
        s = sorted(xs)
        idx = q * (len(s) - 1)
        lo_i, hi_i = math.floor(idx), math.ceil(idx)
        return s[lo_i] + (s[hi_i] - s[lo_i]) * (idx - lo_i)

    n = max(1, len(cases))
    total_per_case = [a + b + d for a, b, d in zip(retrieve_times, prefix_times, ngram_times)]
    return {
        "corpus_messages": len(corpus),
        "indexed_sentences": pm.sentence_count,
        "skipped_placeholder_sentences": pm.skipped_placeholder_sentences,
        "cases": len(cases),
        "init_ms": round(init_ms, 3),
        "latency_ms_per_case": {
            "retrieve_mean": round(sum(retrieve_times) / n, 4),
            "retrieve_p50": round(_p(retrieve_times, 0.50), 4),
            "retrieve_p95": round(_p(retrieve_times, 0.95), 4),
            "prefix_memory_mean": round(sum(prefix_times) / n, 4),
            "ngram_bonus_mean": round(sum(ngram_times) / n, 4),
            "combined_mean": round(sum(total_per_case) / n, 4),
            "combined_p95": round(_p(total_per_case, 0.95), 4),
        },
        "l1_retrieval": {
            "non_empty_cases": non_empty_l1,
            "coverage_rate": round(non_empty_l1 / n, 4),
            "avg_examples_when_non_empty": round(total_l1_examples / max(1, non_empty_l1), 2),
            "avg_chars_when_non_empty": round(total_l1_chars / max(1, non_empty_l1), 1),
            "bridge_hit2_in_retrieved": l1_bridge_hits,
        },
        "l2_prefix_memory": {
            "cases_with_candidates": has_prefix_cands,
            "coverage_rate": round(has_prefix_cands / n, 4),
            "top1_hit2": prefix_top1_hit2,
            "top1_hit2_rate_given_cand": round(prefix_top1_hit2 / max(1, has_prefix_cands), 4),
            "top1_hit2_rate_overall": round(prefix_top1_hit2 / n, 4),
            "top3_hit2": prefix_top3_hit2,
            "top3_hit2_rate_given_cand": round(prefix_top3_hit2 / max(1, has_prefix_cands), 4),
            "top3_hit2_rate_overall": round(prefix_top3_hit2 / n, 4),
        },
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--corpus", type=Path, default=ROOT / "data/corpus.jsonl")
    ap.add_argument("--cases", type=Path, default=ROOT / "data/cases/dev.jsonl")
    args = ap.parse_args(argv)
    report = _benchmark_cli(args.corpus, args.cases)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
