#!/usr/bin/env python3
"""Token-healing, multi-candidate phrase beam decoder with calibrated confidence scoring.

Pure Python stdlib client for llama-server (plus GGUF v3 binary header vocab loading).
"""
from __future__ import annotations

import bisect
import collections
import gc
import hashlib
import http.client
import json
import math
import re
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Collection

import chinese_words as cw
import eval_metrics as em

SENT_END_RE = em.SENT_END_RE
CLAUSE_RE = re.compile(r"[，,、：:]")
_FULL_CLAUSE_CHARS: frozenset[str] = frozenset("，、：")
_TECH_PREV_RE = re.compile(r"[A-Za-z0-9_.]")
_TECH_NEXT_RE = re.compile(r"[A-Za-z0-9_/]")
_CONTRACT_APOS_RE = re.compile(r"(?<=[A-Za-z])'(?=[A-Za-z])")
_OPEN_CLOSE_PAIRS: dict[str, str] = {
    "(": ")",
    "（": "）",
    "[": "]",
    "【": "】",
    "{": "}",
    "《": "》",
    "“": "”",
    "‘": "’",
}
_CLOSE_TO_OPEN: dict[str, str] = {v: k for k, v in _OPEN_CLOSE_PAIRS.items()}
_SYM_QUOTES: frozenset[str] = frozenset(('"', "'", "`"))
_BRACKETS = re.escape("".join(_OPEN_CLOSE_PAIRS) + "".join(_CLOSE_TO_OPEN))
_PAIRED_TOKEN = re.compile(rf"""\\.|`+|["'{_BRACKETS}]""")


def _is_clause_delim_at(full_text: str, pos: int) -> bool:
    """Context-aware clause delimiter check preserving technical tokens (12:30, std::vector, 65,536)."""
    if pos < 0 or pos >= len(full_text):
        return False
    ch = full_text[pos]
    if ch in _FULL_CLAUSE_CHARS:
        return True
    prev_ch = full_text[pos - 1] if pos > 0 else ""
    next_ch = full_text[pos + 1] if pos + 1 < len(full_text) else ""
    if ch == ",":
        return not (prev_ch.isdigit() and next_ch.isdigit())
    if ch == ":":
        if prev_ch == ":" or next_ch == ":":
            return False
        if full_text[pos : pos + 3] == "://":
            return False
        if prev_ch and next_ch and _TECH_PREV_RE.match(prev_ch) and _TECH_NEXT_RE.match(next_ch):
            return False
        return True
    return False


def _find_clause_delim(full_text: str, start: int, end: int) -> int | None:
    for pos in range(max(0, start), min(len(full_text), end)):
        if _is_clause_delim_at(full_text, pos):
            return pos
    return None


def _balanced_prefix_length(prefix: str, text: str, suffix: str) -> int:
    """Find the earliest unclosed opener introduced by the suggestion."""
    line = prefix + text + suffix
    begin, end = len(prefix), len(prefix) + len(text)
    stack: list[tuple[str, int]] = []
    quote = None
    start = -1
    bridged: dict[str, int] = {}
    for match in _PAIRED_TOKEN.finditer(line):
        token, pos = match[0], match.start()
        if token.startswith("\\") or (token == "'" and _CONTRACT_APOS_RE.match(line, pos)):
            continue
        if quote is not None:
            # Other quotes and brackets in strings / code spans are literal.
            if token == quote:
                if begin <= start < end <= pos:
                    bridged[quote] = start
                quote = None
        elif token[0] in _SYM_QUOTES:
            # A final quote after an ASCII word may close unseen left context.
            prev = line[pos - 1] if pos else ""
            if not prefix and pos == end - 1 and prev.isascii() and (prev.isalnum() or prev == "_"):
                continue
            if token == "'" and prev in ("s", "S") and line[pos + 1:pos + 2].isspace():
                continue
            quote, start = token, pos
        elif token in _OPEN_CLOSE_PAIRS:
            stack.append((token, pos))
        elif stack and _CLOSE_TO_OPEN.get(token) == stack[-1][0]:
            stack.pop()
    if quote is not None:
        # A balanced pair wholly to the right cannot supply our closing quote.
        stack.append((quote, bridged.get(quote, start)))
    return min((pos - begin for _, pos in stack if begin <= pos < end), default=len(text))


FIM_PREFIX_TOKEN = "<|fim_prefix|>"
FIM_SUFFIX_TOKEN = "<|fim_suffix|>"
FIM_MIDDLE_TOKEN = "<|fim_middle|>"
FIM_STOP_TOKENS: tuple[str, ...] = ("\n", "<|fim_pad|>", "<|endoftext|>", "<|file_sep|>")
_PUNCT_OR_DELIM_CHARS = frozenset(".,;:!?。，；：！？、/\\_-()[]{}'\"`") | frozenset(_CLOSE_TO_OPEN)
_HAN_CHAR = re.compile(r"[\u3400-\u9fff]")
_IDENTIFIER = re.compile(r"[.\\/-]*[A-Za-z0-9_]+(?:[.\\/:-]+[A-Za-z0-9_]+)*")


def direct_suffix_overlap(text: str, line_suffix: str) -> int:
    """Length in text that directly matches the right context, ignoring edge spaces.

    A short anchor is enough to suppress duplicate text, but not to endorse a
    closure when both strings continue differently after the anchor.
    """
    left, right = text.strip(), line_suffix.strip()
    if not left or not right or not (left.startswith(right) or right.startswith(left)):
        return 0
    return len(text) - len(text.lstrip()) + min(len(left), len(right))


def trim_suffix_overlap(pred: str, line_suffix: str) -> str:
    """Deterministically remove overlap/overshoot between a mid-line prediction and `line_suffix`.

    Handles:
      1. Already-present suppression (`line_suffix.lstrip().startswith(pred.strip())` -> `""`).
      2. Boundary suffix-prefix overlap (`pred.endswith(s[:k])`).
      3. Mid-prediction overshoot cut (`pred.find(s[:m])` for m in min(6, len(s))..2).
      4. Duplicate boundary whitespace when `line_suffix` starts with a space.
    """
    if not pred:
        return ""
    if not line_suffix or not line_suffix.strip():
        return pred
    s_raw = line_suffix
    s = line_suffix.lstrip()
    if pred.strip() and s.startswith(pred.strip()):
        return ""

    out = pred
    # 1. Overshoot cut: if prediction generated past the start of `s`, cut at the earliest alignment.
    if len(s) >= 2:
        for m in range(min(6, len(s)), 1, -1):
            anchor = s[:m]
            pos = out.find(anchor)
            if pos >= 0:
                out = out[:pos]
                break

    # 2. Boundary suffix-prefix overlap (e.g. `out` ends with `s[:k]`).
    if out and s:
        max_k = min(len(out), len(s))
        for k in range(max_k, 0, -1):
            if out.endswith(s[:k]):
                if k >= 2 or s[0] in _PUNCT_OR_DELIM_CHARS:
                    out = out[:-k]
                    break

    # 3. Tidy duplicate boundary space.
    if s_raw.startswith(" ") and out.endswith(" "):
        out = out.rstrip(" ")

    # 4. Re-check already-present after trimming.
    if not out.strip():
        return ""
    if s.startswith(out.strip()):
        return ""
    return out

DEFAULT_CFG: dict = {
    "heal_tokens": True,
    "beam_width": 3,
    "n_predict": 16,
    "stop": ["\n"],
    "early_exit_prob": 0.03,
    "ext_bar": 0.0,
    "ngram_weight": 0.25,
    "fast_dominance": False,
    "dominance_prob": 0.42,
    "dominance_ratio": 2.5,
    # Dynamic confidence truncation (active when ext_bar > 0.0 and dynamic_truncation=True)
    "dynamic_truncation": True,
    "ext_mid_chars": 4,
    "ext_mid_bar": 0.45,
    "ext_long_chars": 7,
    "ext_long_bar": 0.78,
    "ext_cum_short": 0.22,
    "ext_cum_mid": 0.32,
    "ext_cum_long": 0.65,
    "ext_max_unbacked_chars": 14,
    "ext_cap_soft_prob": 0.95,
    "cliff_prev_min": 0.55,
    "cliff_abs_bar": 0.38,
    "cliff_ratio": 0.50,
}


def _clamp01(x: float) -> float:
    if math.isnan(x) or x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    return float(x)


def _safe_log(p: float) -> float:
    if p <= 1e-12:
        return -27.631021115928547  # log(1e-12)
    if p >= 1.0:
        return 0.0
    return math.log(p)


def _gpt2_unicode_to_bytes() -> dict[str, int]:
    bs = (
        list(range(ord("!"), ord("~") + 1))
        + list(range(ord("¡"), ord("¬") + 1))
        + list(range(ord("®"), ord("ÿ") + 1))
    )
    cs = bs[:]
    n = 0
    for b in range(256):
        if b not in bs:
            bs.append(b)
            cs.append(256 + n)
            n += 1
    return {chr(c): b for b, c in zip(bs, cs)}


_GPT2_U2B = _gpt2_unicode_to_bytes()


def _gbnf_escape(s: str) -> str:
    out: list[str] = []
    for ch in s:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        else:
            out.append(ch)
    return "".join(out)


def _gbnf_prefix_grammar(tail: str) -> str:
    return f'root ::= "{_gbnf_escape(tail)}" [^\\n]*'


@dataclass
class VocabIndex:
    """Compact lookup tables over a model's BPE vocabulary for token healing."""

    bytes_to_ids: dict[bytes, int | tuple[int, ...] | list[int]] = field(default_factory=dict)
    id_to_bytes: dict[int, bytes] = field(default_factory=dict)
    id_to_str: dict[int, str] = field(default_factory=dict)
    prefix_has_longer: set[str] = field(default_factory=set)
    _sorted_tokens: list[bytes] = field(default_factory=list, repr=False, init=False)

    def prepare_prefix_lookup(self) -> None:
        if not self._sorted_tokens:
            self._sorted_tokens = sorted(self.bytes_to_ids)

    def prefix_ids(self, prefix: bytes, keep: bytes | None) -> set[int]:
        """First tokens for an exact UTF-8 prefix followed by non-newline text."""
        if not self._sorted_tokens or not prefix:
            return set()
        ids = set(self.ids_for_bytes(keep)) if keep else set()
        start = bisect.bisect_left(self._sorted_tokens, prefix)
        for i in range(start, len(self._sorted_tokens)):
            raw = self._sorted_tokens[i]
            if not raw.startswith(prefix):
                break
            if b"\n" not in raw:
                ids.update(self.ids_for_bytes(raw))
            if len(ids) > 128:
                return set()  # Let the grammar handle broad prefixes.
        return ids

    @classmethod
    def from_tokens(cls, tokens: dict[int, str] | list[str]) -> "VocabIndex":
        idx = cls()
        tmp_b2i: dict[bytes, list[int]] = {}
        items = tokens.items() if isinstance(tokens, dict) else enumerate(tokens)
        for tid, tok_str in items:
            if not isinstance(tok_str, str) or not tok_str:
                continue
            raw_b = tok_str.encode("utf-8")
            idx.id_to_bytes[tid] = raw_b
            idx.id_to_str[tid] = tok_str
            lst = tmp_b2i.get(raw_b)
            if lst is None:
                tmp_b2i[raw_b] = [tid]
            else:
                lst.append(tid)
            if len(tok_str) >= 2 and "\n" not in tok_str and "\r" not in tok_str:
                max_k = min(len(tok_str) - 1, 4)
                for k in range(1, max_k + 1):
                    idx.prefix_has_longer.add(tok_str[:k])
        idx.bytes_to_ids = {b: (ids[0] if len(ids) == 1 else tuple(ids)) for b, ids in tmp_b2i.items()}
        return idx

    @classmethod
    def from_gguf(cls, path: Path, keep_id_to_str: bool = False) -> "VocabIndex":
        idx = cls()
        with open(path, "rb") as f:
            header = f.read(24)
            if len(header) < 24:
                return idx
            magic, version, _n_tensors, n_kv = struct.unpack("<4sIQQ", header)
            if magic != b"GGUF" or version < 2:
                return idx

            def read_str() -> str:
                (ln,) = struct.unpack("<Q", f.read(8))
                return f.read(ln).decode("utf-8", errors="replace")

            def skip_val(vt: int) -> None:
                if vt in (0, 1, 7):
                    f.seek(1, 1)
                elif vt in (2, 3):
                    f.seek(2, 1)
                elif vt in (4, 5, 6):
                    f.seek(4, 1)
                elif vt in (10, 11, 12):
                    f.seek(8, 1)
                elif vt == 8:
                    (ln,) = struct.unpack("<Q", f.read(8))
                    f.seek(ln, 1)
                elif vt == 9:
                    atype, alen = struct.unpack("<IQ", f.read(12))
                    sizes = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
                    if atype in sizes:
                        f.seek(sizes[atype] * alen, 1)
                    elif atype == 8:
                        for _ in range(alen):
                            (ln,) = struct.unpack("<Q", f.read(8))
                            f.seek(ln, 1)
                    else:
                        for _ in range(alen):
                            skip_val(atype)

            model_type = "gpt2"
            raw_tokens: list[str] = []
            tok_types: list[int] | None = None

            for _ in range(n_kv):
                key = read_str()
                (vt,) = struct.unpack("<I", f.read(4))
                if key == "tokenizer.ggml.model" and vt == 8:
                    model_type = read_str()
                elif key == "tokenizer.ggml.tokens" and vt == 9:
                    atype, alen = struct.unpack("<IQ", f.read(12))
                    if atype == 8:
                        raw_tokens = [read_str() for _ in range(alen)]
                elif key == "tokenizer.ggml.token_type" and vt == 9:
                    atype, alen = struct.unpack("<IQ", f.read(12))
                    if atype in (4, 5):
                        fmt = "I" if atype == 4 else "i"
                        tok_types = list(struct.unpack(f"<{alen}{fmt}", f.read(4 * alen)))
                else:
                    skip_val(vt)

        is_gpt2 = model_type == "gpt2"
        u2b = _GPT2_U2B
        byte_re = re.compile(r"^<0x([0-9A-Fa-f]{2})>$")
        tmp_b2i: dict[bytes, int | tuple[int, ...]] = {}

        for tid, raw_s in enumerate(raw_tokens):
            ttype = tok_types[tid] if (tok_types is not None and tid < len(tok_types)) else 1
            # Keep normal tokens (1) and byte tokens (6); skip special/control (3, 4, etc.)
            if ttype not in (1, 6):
                continue
            raw_b: bytes | None = None
            if is_gpt2:
                try:
                    raw_b = bytes([u2b[c] for c in raw_s])
                except KeyError:
                    raw_b = raw_s.encode("utf-8")
            else:
                m_byte = byte_re.match(raw_s)
                if m_byte:
                    raw_b = bytes([int(m_byte.group(1), 16)])
                else:
                    raw_b = raw_s.replace("\u2581", " ").encode("utf-8")

            if not raw_b:
                continue
            idx.id_to_bytes[tid] = raw_b
            prev_id = tmp_b2i.get(raw_b)
            if prev_id is None:
                tmp_b2i[raw_b] = tid
            elif isinstance(prev_id, int):
                tmp_b2i[raw_b] = (prev_id, tid)
            else:
                tmp_b2i[raw_b] = (*prev_id, tid)
            if ttype != 1:
                continue
            try:
                tok_str = raw_b.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if "\x00" in tok_str:
                continue
            if keep_id_to_str:
                idx.id_to_str[tid] = tok_str
            if len(tok_str) >= 2 and "\n" not in tok_str and "\r" not in tok_str:
                max_k = min(len(tok_str) - 1, 4)
                for k in range(1, max_k + 1):
                    idx.prefix_has_longer.add(tok_str[:k])

        idx.bytes_to_ids = tmp_b2i
        del raw_tokens, tok_types
        gc.collect()
        return idx

    def ids_for_bytes(self, raw_b: bytes) -> tuple[int, ...]:
        val = self.bytes_to_ids.get(raw_b)
        if val is None:
            return ()
        if isinstance(val, int):
            return (val,)
        return tuple(val)

    def str_for_id(self, tid: int) -> str | None:
        s = self.id_to_str.get(tid)
        if s is not None:
            return s
        raw_b = self.id_to_bytes.get(tid)
        if raw_b is None:
            return None
        try:
            return raw_b.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def proper_prefix_ban_list(self, tail_bytes: bytes, keep_bytes: bytes | None = None) -> list[list]:
        ban: list[list] = []
        seen: set[int] = set()
        for k in range(1, len(tail_bytes)):
            sub = tail_bytes[:k]
            if keep_bytes is not None and sub == keep_bytes:
                continue
            for tid in self.ids_for_bytes(sub):
                if tid not in seen:
                    seen.add(tid)
                    ban.append([tid, False])
        return ban


_VOCAB_CACHE: dict[Path, VocabIndex] = {}


def load_vocab_index(model_path: Path) -> VocabIndex:
    resolved = model_path.resolve()
    cached = _VOCAB_CACHE.get(resolved)
    if cached is not None:
        return cached
    idx = VocabIndex.from_gguf(resolved)
    _VOCAB_CACHE[resolved] = idx
    return idx


@dataclass
class _Step1Cand:
    suffix: str          # new characters beyond prompt (backed-up tail already stripped)
    full_token: str      # full token emitted from prompt[:-healed_chars]
    p_cal: float         # calibrated conditional probability given prompt
    healed_chars: int    # 0 if unhealed, m > 0 if mid-token healed


@dataclass
class _RolledCandidate:
    pred: str
    raw: str
    lps: list[float]
    pieces: list[str]
    sent_lps: list[float]
    sent_pieces: list[str]
    healed_chars: int
    rerank_bonus: float = 0.0
    mem_conf: float = 0.0
    from_extra: bool = False
    rank_score: float = float("-inf")


class CompletionDecoder:
    """Token-healing, multi-candidate beam decoder with calibrated confidence scoring."""

    def __init__(self, server, cfg: dict | None = None, model_path: Path | None = None):
        self.server = server
        merged = {**DEFAULT_CFG, **(cfg or {})}
        self.cfg = merged
        self.heal_tokens: bool = bool(merged["heal_tokens"])
        self.beam_width: int = max(1, int(merged["beam_width"]))
        self.n_predict: int = max(1, int(merged["n_predict"]))
        self.stop: list[str] = list(merged["stop"])
        self.early_exit_prob: float = float(merged["early_exit_prob"])
        self.ext_bar: float = float(merged["ext_bar"])
        self.ngram_weight: float = float(merged["ngram_weight"])
        self.fast_dominance: bool = bool(merged["fast_dominance"])
        self.dominance_prob: float = float(merged["dominance_prob"])
        self.dominance_ratio: float = float(merged["dominance_ratio"])
        self.dynamic_truncation: bool = bool(merged["dynamic_truncation"])
        self._phrase_vocab: Collection[str] | None = merged.get("phrase_vocab")
        self.ext_mid_chars: int = max(2, int(merged["ext_mid_chars"]))
        self.ext_mid_bar: float = float(merged["ext_mid_bar"])
        self.ext_long_chars: int = max(self.ext_mid_chars, int(merged["ext_long_chars"]))
        self.ext_long_bar: float = float(merged["ext_long_bar"])
        self.ext_cum_short: float = float(merged["ext_cum_short"])
        self.ext_cum_mid: float = float(merged["ext_cum_mid"])
        self.ext_cum_long: float = float(merged["ext_cum_long"])
        self.ext_max_unbacked_chars: int = max(4, int(merged["ext_max_unbacked_chars"]))
        self.ext_cap_soft_prob: float = float(merged["ext_cap_soft_prob"])
        self.cliff_prev_min: float = float(merged["cliff_prev_min"])
        self.cliff_abs_bar: float = float(merged["cliff_abs_bar"])
        self.cliff_ratio: float = float(merged["cliff_ratio"])
        srv_cfg = getattr(server, "cfg", None) or {}
        self.seed: int = int(merged.get("seed", srv_cfg.get("seed", 42)))

        if merged.get("vocab") is not None:
            self.vocab = VocabIndex.from_tokens(merged["vocab"])
        else:
            mp = model_path if model_path is not None else getattr(server, "model_path", None)
            if mp is not None and Path(mp).exists():
                self.vocab = load_vocab_index(Path(mp))
            else:
                self.vocab = VocabIndex()

        self._http_mode: bool | None = None
        self._id_slot: int | None = merged.get("id_slot")
        self._inference_cache = merged.get("inference_cache")
        self._tls = threading.local()
        self._tok_cache: collections.OrderedDict[str, list[dict]] = collections.OrderedDict()
        self._tok_cache_lock = threading.Lock()
        self._fim_ids: tuple[int, int, int] | None = None
        self._fim_ids_checked = False

    # ---------------------------------------------------------------- transport

    def _transport_mode(self) -> str:
        if hasattr(self.server, "completion"):
            return "mock_rich"
        if getattr(self.server, "proc", None) is not None:
            return "http"
        if self._http_mode is not None:
            return "http" if self._http_mode else "complete_only"
        port = getattr(self.server, "port", None)
        if port:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=0.5) as r:
                    ok = json.loads(r.read()).get("status") == "ok"
                    self._http_mode = bool(ok)
                    return "http" if self._http_mode else "complete_only"
            except Exception:
                self._http_mode = False
        else:
            self._http_mode = False
        return "complete_only"

    def _post_json(self, path: str, payload: dict) -> dict:
        port = int(self.server.port)
        body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json", "Connection": "keep-alive"}
        if api_key := getattr(self.server, "api_key", None):
            headers["Authorization"] = f"Bearer {api_key}"
        # Thread-local persistent HTTP/1.1 Keep-Alive connection with 1 auto-reconnect retry.
        for attempt in range(2):
            conn: http.client.HTTPConnection | None = getattr(self._tls, "conn", None)
            conn_port: int | None = getattr(self._tls, "port", None)
            if conn is None or conn_port != port:
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
                self._tls.conn = conn
                self._tls.port = port
            try:
                conn.request("POST", path, body=body, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
                if resp.status >= 400:
                    raise urllib.error.HTTPError(
                        f"http://127.0.0.1:{port}{path}", resp.status, resp.reason, resp.headers, None
                    )
                return json.loads(data)
            except (http.client.HTTPException, ConnectionError, BrokenPipeError, OSError):
                try:
                    conn.close()
                except OSError:
                    pass
                self._tls.conn = None
                self._tls.port = None
                if attempt == 1:
                    raise
        raise RuntimeError("unreachable")

    def _inject_slot(self, payload: dict) -> dict:
        if self._id_slot is not None and "id_slot" not in payload and self._transport_mode() == "http":
            srv_cfg = getattr(self.server, "cfg", None) or {}
            if int(srv_cfg.get("n_parallel", 1)) >= 2:
                payload = {**payload, "id_slot": int(self._id_slot)}
        return payload

    def _tokenize_line(self, line: str) -> list[dict]:
        with self._tok_cache_lock:
            cached = self._tok_cache.get(line)
            if cached is not None:
                self._tok_cache.move_to_end(line)
                return cached
        raw = self._post_json("/tokenize", {"content": line, "with_pieces": True}).get("tokens", [])
        out: list[dict] = []
        for t in raw:
            tid = t.get("id", -1)
            piece = t.get("piece")
            if isinstance(piece, str):
                pb = piece.encode("utf-8")
            elif isinstance(piece, list):
                pb = bytes(piece)
            elif tid in self.vocab.id_to_bytes:
                pb = self.vocab.id_to_bytes[tid]
            else:
                pb = b""
            out.append({"id": tid, "bytes": pb})
        with self._tok_cache_lock:
            self._tok_cache[line] = out
            self._tok_cache.move_to_end(line)
            while len(self._tok_cache) > 256:
                self._tok_cache.popitem(last=False)
        return out

    def _tokenize(self, text: str) -> list[dict]:
        """Return list of {'id': int, 'bytes': bytes} covering trailing line of `text`."""
        mode = self._transport_mode()
        if mode == "mock_rich" and hasattr(self.server, "tokenize"):
            raw = self.server.tokenize(text)
            out: list[dict] = []
            for t in raw:
                tid = t.get("id", -1)
                piece = t.get("piece")
                if isinstance(piece, str):
                    pb = piece.encode("utf-8")
                elif isinstance(piece, list):
                    pb = bytes(piece)
                elif tid in self.vocab.id_to_bytes:
                    pb = self.vocab.id_to_bytes[tid]
                else:
                    pb = b""
                out.append({"id": tid, "bytes": pb})
            return out
        if mode == "http":
            # Qwen3 BPE merges never cross '\n'; tokenize only the last line and LRU-cache it!
            nl = text.rfind("\n")
            tail_line = text[nl + 1 :] if nl >= 0 else text
            return self._tokenize_line(tail_line)
        return self._fallback_tokenize(text)

    def _fallback_tokenize(self, text: str) -> list[dict]:
        out: list[dict] = []
        i = 0
        n = len(text)
        while i < n:
            matched = False
            for k in range(min(6, n - i), 0, -1):
                sub_b = text[i : i + k].encode("utf-8")
                ids = self.vocab.ids_for_bytes(sub_b)
                if ids:
                    out.append({"id": ids[0], "bytes": sub_b})
                    i += k
                    matched = True
                    break
            if not matched:
                ch_b = text[i].encode("utf-8")
                out.append({"id": -1, "bytes": ch_b})
                i += 1
        return out

    def _raw_completion(self, payload: dict) -> dict:
        mode = self._transport_mode()
        if mode == "mock_rich":
            return self.server.completion(payload)
        if mode == "http":
            cache = self._inference_cache
            if cache is None or not payload.get("cache_prompt"):
                return self._post_json("/completion", self._inject_slot(payload))
            probe = (payload.get("n_predict") == 1 and payload.get("n_probs", 0) > 1
                     and payload.get("post_sampling_probs"))
            if probe:
                # We consume the distribution, never the sampled text. If a
                # random sample ends in a newline, stop matching otherwise
                # drops the whole distribution, including valid top choices.
                payload = {**payload, "stop": []}
            elif payload.get("temperature") != 0:
                return self._post_json("/completion", self._inject_slot(payload))
            # A longer spelling can select the same Han head. Reuse its
            # probability probe or greedy continuation across slots, but
            # never the final scoring, pinyin match or user-visible choice.
            key_data = {k: v for k, v in payload.items() if k != "id_slot"}
            key = hashlib.sha256(json.dumps(key_data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            hit = cache.get(key)
            if hit is not None:
                return hit
            result = self._post_json("/completion", self._inject_slot(payload))
            if result.get("completion_probabilities") and not result.get("error") and not result.get("truncated"):
                cache.put(key, {"content": result.get("content", ""),
                                "stop_type": result.get("stop_type"),
                                "completion_probabilities": result["completion_probabilities"]})
            return result
        # Fallback to server.complete(prompt, n_predict, stop, cache_prompt=...)
        r = self.server.complete(
            payload["prompt"],
            payload["n_predict"],
            payload.get("stop", self.stop),
            cache_prompt=payload.get("cache_prompt", True),
        )
        content = r.get("content", "")
        lps = list(r.get("lps", []))
        # Reconstruct approximate pieces per lp when only complete() is available
        cps = []
        if lps:
            chunk = max(1, math.ceil(len(content) / len(lps))) if content else 0
            for idx_lp, lp in enumerate(lps):
                piece = content[idx_lp * chunk : (idx_lp + 1) * chunk] if chunk else ""
                cps.append({"token": piece, "logprob": lp, "top_logprobs": [{"token": piece, "logprob": lp}]})
        return {"content": content, "completion_probabilities": cps}

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _tok_entry_bytes(entry: dict) -> bytes:
        b = entry.get("bytes")
        if isinstance(b, list):
            return bytes(b)
        if isinstance(b, (bytes, bytearray)):
            return bytes(b)
        tok = entry.get("token", "")
        return tok.encode("utf-8") if isinstance(tok, str) else b""

    def _tok_entry_str(self, entry: dict) -> str | None:
        tid = entry.get("id")
        if isinstance(tid, int):
            s = self.vocab.str_for_id(tid)
            if s is not None:
                return s
        raw_b = self._tok_entry_bytes(entry)
        if raw_b:
            try:
                return raw_b.decode("utf-8")
            except UnicodeDecodeError:
                return None
        tok = entry.get("token")
        return tok if isinstance(tok, str) else None

    def _find_heal_backups(self, prompt: str, prefix: str) -> list[tuple[int, str, list[dict]]]:
        """Return valid (m_chars, tail_str, span_tokens) backups sorted by m descending.

        Guarantees:
        1. Never backs up past `prefix` (1 <= m <= min(len(effective_prefix), 4)).
        2. `prompt[:-m]` aligns strictly to a prompt token boundary.
        3. Vocab contains at least one multi-char token strictly longer than `tail_str`.
        """
        if not self.heal_tokens or not prefix or not self.vocab.prefix_has_longer:
            return []

        # Defensive clamp: ensure we never back up more chars than prompt shares with prefix
        eff_prefix = prefix
        if not prompt.endswith(eff_prefix):
            matched_len = 0
            for k in range(1, len(prefix) + 1):
                if prompt.endswith(prefix[-k:]):
                    matched_len = k
            if matched_len == 0:
                return []
            eff_prefix = prefix[-matched_len:]

        # Fast 0.001ms pre-gate: skip /tokenize completely when no suffix of eff_prefix can heal!
        max_k = min(4, len(eff_prefix))
        if not any(eff_prefix[-k:] in self.vocab.prefix_has_longer for k in range(1, max_k + 1)):
            return []

        prefix_bytes = eff_prefix.encode("utf-8")
        # In http mode, _tokenize returns the trailing line after the last '\n'.
        nl = prompt.rfind("\n") if self._transport_mode() == "http" else -1
        target_text = prompt[nl + 1 :] if nl >= 0 else prompt
        toks = self._tokenize(prompt)
        if not toks:
            return []

        # Verify tokenizer byte total matches target text UTF-8 bytes before trusting offsets
        target_bytes = target_text.encode("utf-8")
        total_tok_bytes = sum(len(t["bytes"]) for t in toks)
        if total_tok_bytes != len(target_bytes):
            return []

        backups: list[tuple[int, str, list[dict]]] = []
        acc_chunks: list[bytes] = []
        acc_len = 0

        for idx in range(len(toks) - 1, -1, -1):
            tb = toks[idx]["bytes"]
            acc_len += len(tb)
            if acc_len > len(prefix_bytes):
                break  # NEVER cross the start boundary of prefix!
            acc_chunks.append(tb)
            span_b = b"".join(reversed(acc_chunks))
            if not prefix_bytes.endswith(span_b):
                break
            try:
                tail = span_b.decode("utf-8")
            except UnicodeDecodeError:
                continue  # split inside a multi-byte UTF-8 char; try one more token back
            m = len(tail)
            if m > 4:
                break
            if m >= 1 and "\n" not in tail and "\r" not in tail and tail in self.vocab.prefix_has_longer:
                backups.append((m, tail, toks[idx:]))

        backups.sort(key=lambda x: x[0], reverse=True)
        return backups

    # ---------------------------------------------------------------- step-1 probes

    def _restricted_probe(self, payload: dict, ids: set[int]) -> dict:
        """Obtain one probability table over a known, small set of tokens.

        A uniform logit offset preserves relative odds within the set. Only
        accept the fast path when the server returns exactly those IDs after
        top-k. Missing tokens (including partial UTF-8), unsupported options
        and truncated responses all fall back to the original grammar.
        """
        if self._inference_cache is not None and 1 < len(ids) <= 128:
            fast = {**payload, "top_k": len(ids), "n_probs": len(ids),
                    "logit_bias": [[i, 64.0] for i in sorted(ids)]}
            del fast["grammar"]
            try:
                result = self._raw_completion(fast)
                cps = result.get("completion_probabilities") or []
                entries = cps[0].get("top_probs", []) if cps else []
                if (not result.get("error") and not result.get("truncated")
                        and len(entries) == len(ids) and {e.get("id") for e in entries} == ids
                        and all(0 <= e.get("prob", -1) <= 1 for e in entries)
                        and abs(sum(e["prob"] for e in entries) - 1) < 1e-4):
                    # Never mutate an entry shared with the inference cache.
                    row = {**cps[0], "top_probs": entries[:payload["n_probs"]]}
                    return {**result, "completion_probabilities": [row]}
            except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException):
                pass
        return self._raw_completion(payload)

    def probe_choices(self, payload: dict, choices: list[str]) -> dict:
        # A valid first token can also end inside a character or a multi-token
        # word. Include every byte prefix in the model's vocabulary.
        ids: set[int] = set()
        for word in choices:
            raw = word.encode("utf-8")
            for end in range(1, len(raw) + 1):
                ids.update(self.vocab.ids_for_bytes(raw[:end]))
        return self._restricted_probe(payload, ids)

    def _probe_unhealed_step1(self, prompt: str, cache_prompt: bool, scale: float = 1.0) -> list[_Step1Cand]:
        if scale <= 0.0:
            return []
        d = self._raw_completion({
            "prompt": prompt,
            "n_predict": 1,
            "temperature": 1.0,
            "top_k": 128,
            "top_p": 1.0,
            "min_p": 0.0,
            "n_probs": max(24, self.beam_width * 6),
            "post_sampling_probs": True,
            "stop": self.stop,
            "cache_prompt": cache_prompt,
            "seed": self.seed,
        })
        cps = d.get("completion_probabilities", [])
        if not cps:
            return []
        cp0 = cps[0]
        entries = cp0.get("top_probs")
        from_logprobs = False
        if entries is None:
            entries = cp0.get("top_logprobs", [])
            from_logprobs = True
        if not entries:
            entries = [cp0]
            from_logprobs = "prob" not in cp0

        out: list[_Step1Cand] = []
        seen: set[str] = set()
        for e in entries:
            tok_s = self._tok_entry_str(e)
            if not tok_s or tok_s in seen:
                continue
            if tok_s[0] in "\r\n":
                continue
            p = math.exp(e.get("logprob", float("-inf"))) if from_logprobs else float(e.get("prob", 0.0))
            if p <= 0.0:
                continue
            seen.add(tok_s)
            out.append(_Step1Cand(suffix=tok_s, full_token=tok_s, p_cal=_clamp01(scale * p), healed_chars=0))
        out.sort(key=lambda c: c.p_cal, reverse=True)
        return out

    def _probe_healed_fast(
        self,
        base_prompt: str,
        tail: str,
        keep_bytes: bytes | None,
        cache_prompt: bool,
    ) -> list[tuple[str, bytes, float]]:
        """Unmasked fast top-256 probe (0 GBNF CPU cost) with fallback to GBNF grammar."""
        tail_b = tail.encode("utf-8")
        # Proper byte prefixes of tail that must not be included
        proper_b = {tail_b[:k] for k in range(1, len(tail_b)) if keep_bytes is None or tail_b[:k] != keep_bytes}
        try:
            d = self._raw_completion({
                "prompt": base_prompt,
                "n_predict": 1,
                "temperature": 1.0,
                "top_k": 256,
                "top_p": 1.0,
                "min_p": 0.0,
                "n_probs": 256,
                "post_sampling_probs": True,
                "stop": self.stop,
                "cache_prompt": cache_prompt,
                "seed": self.seed,
            })
        except Exception:
            return self._probe_grammar_probs(base_prompt, tail, keep_bytes, cache_prompt)

        cps = d.get("completion_probabilities", [])
        if cps:
            cp0 = cps[0]
            entries = list(cp0.get("top_probs") or [])
            from_lp = False
            if not entries:
                entries = list(cp0.get("top_logprobs") or [])
                from_lp = True
            matched: list[tuple[str, bytes, float]] = []
            seen_b: set[bytes] = set()
            matched_mass = 0.0
            has_healed_or_exact = False
            for e in entries:
                eb = self._tok_entry_bytes(e)
                if not eb or eb in seen_b or eb in proper_b:
                    continue
                is_keep = keep_bytes is not None and eb == keep_bytes
                is_tail = eb.startswith(tail_b)
                if not (is_keep or is_tail):
                    continue
                tok_s = self._tok_entry_str(e)
                if tok_s is None:
                    continue
                raw_p = math.exp(e.get("logprob", float("-inf"))) if from_lp else float(e.get("prob", 0.0))
                if raw_p <= 0.0:
                    continue
                seen_b.add(eb)
                matched.append((tok_s, eb, raw_p))
                matched_mass += raw_p
                if is_tail:
                    has_healed_or_exact = True
            if matched_mass >= 0.01 and has_healed_or_exact:
                return [(s, b, p / matched_mass) for s, b, p in matched]

        return self._probe_grammar_probs(base_prompt, tail, keep_bytes, cache_prompt)

    def _probe_grammar_probs(
        self,
        base_prompt: str,
        tail: str,
        keep_bytes: bytes | None,
        cache_prompt: bool,
    ) -> list[tuple[str, bytes, float]]:
        """Query step-1 normalized probabilities over {keep_bytes} U {tokens starting with tail}."""
        tail_b = tail.encode("utf-8")
        ban = self.vocab.proper_prefix_ban_list(tail_b, keep_bytes=keep_bytes)
        payload = {
            "prompt": base_prompt,
            "n_predict": 1,
            "temperature": 1.0,
            "top_k": 0,
            "top_p": 1.0,
            "min_p": 0.0,
            "n_probs": 48,
            "post_sampling_probs": True,
            "grammar": _gbnf_prefix_grammar(tail),
            "stop": self.stop,
            "cache_prompt": cache_prompt,
            "seed": self.seed,
        }
        if ban:
            payload["logit_bias"] = ban
        try:
            ids = self.vocab.prefix_ids(tail_b, keep_bytes) if self._inference_cache is not None else set()
            d = self._restricted_probe(payload, ids)
        except Exception:
            return []
        cps = d.get("completion_probabilities", [])
        if not cps:
            return []
        cp0 = cps[0]
        entries = list(cp0.get("top_probs") or [])
        from_lp = False
        if not entries:
            entries = list(cp0.get("top_logprobs") or [])
            from_lp = True
        # Ensure sampled cp0 itself is present
        cp0_id = cp0.get("id")
        if cp0_id is not None and all(e.get("id") != cp0_id for e in entries):
            entries.append(cp0)

        matched: list[tuple[str, bytes, float]] = []
        seen_b: set[bytes] = set()
        for e in entries:
            eb = self._tok_entry_bytes(e)
            if not eb or eb in seen_b:
                continue
            is_keep = keep_bytes is not None and eb == keep_bytes
            is_tail = eb.startswith(tail_b)
            if not (is_keep or is_tail):
                continue
            tok_s = self._tok_entry_str(e)
            if tok_s is None:
                continue
            raw_p = math.exp(e.get("logprob", float("-inf"))) if from_lp else float(e.get("prob", 0.0))
            if raw_p <= 0.0:
                continue
            seen_b.add(eb)
            matched.append((tok_s, eb, raw_p))

        total_p = sum(x[2] for x in matched)
        if total_p <= 0.0:
            return []
        return [(s, b, p / total_p) for s, b, p in matched]

    def _estimate_prefix_mass_raw(self, base_prompt: str, sub_tail: str, cache_prompt: bool) -> float:
        """Estimate total probability mass P(starts with sub_tail | base_prompt) without renormalization inflation."""
        sub_b = sub_tail.encode("utf-8")
        ban = self.vocab.proper_prefix_ban_list(sub_b, keep_bytes=None)
        payload = {
            "prompt": base_prompt,
            "n_predict": 1,
            "temperature": 0.0,
            "n_probs": 32,
            "post_sampling_probs": False,
            "grammar": _gbnf_prefix_grammar(sub_tail),
            "stop": self.stop,
            "cache_prompt": cache_prompt,
            "seed": self.seed,
        }
        if ban:
            payload["logit_bias"] = ban
        try:
            d = self._raw_completion(payload)
        except Exception:
            return 1e-6
        cps = d.get("completion_probabilities", [])
        if not cps:
            return 1e-6
        cp0 = cps[0]
        top_lp = cp0.get("logprob", float("-inf"))
        p_top = math.exp(top_lp) if top_lp > -60.0 else 1e-26
        top_b = self._tok_entry_bytes(cp0)
        mass = p_top if top_b.startswith(sub_b) else 0.0
        for e in cp0.get("top_logprobs", []):
            eb = self._tok_entry_bytes(e)
            if eb != top_b and eb.startswith(sub_b):
                lp = e.get("logprob", float("-inf"))
                if lp > -60.0:
                    mass += math.exp(lp)
        return max(mass, 1e-12)

    def _discover_step1_candidates(
        self,
        prompt: str,
        backups: list[tuple[int, str, list[dict]]],
        cache_prompt: bool,
    ) -> list[_Step1Cand]:
        if not backups:
            return self._probe_unhealed_step1(prompt, cache_prompt=cache_prompt, scale=1.0)

        m_top, tail_top, span_toks = backups[0]
        base_prompt = prompt[:-m_top]
        tail_b = tail_top.encode("utf-8")

        if len(span_toks) == 1:
            # Single trailing prompt token u_1 == tail_top:
            # Fast unmasked top-256 probe avoids GBNF CPU compilation on common prefixes;
            # falls back to GBNF grammar only when matched_mass < 0.01.
            dist = self._probe_healed_fast(base_prompt, tail_top, keep_bytes=None, cache_prompt=cache_prompt)
            if not dist:
                return self._probe_unhealed_step1(prompt, cache_prompt=cache_prompt, scale=1.0)

            p_exact = sum(p for _s, b, p in dist if b == tail_b)
            healed: list[_Step1Cand] = []
            for tok_s, b, p in dist:
                if b != tail_b and len(tok_s) > m_top:
                    suf = tok_s[m_top:]
                    if suf and suf[0] not in "\r\n":
                        healed.append(_Step1Cand(suffix=suf, full_token=tok_s, p_cal=_clamp01(p), healed_chars=m_top))
            healed.sort(key=lambda c: c.p_cal, reverse=True)
            best_h = healed[0].p_cal if healed else 0.0

            need_unhealed = (
                p_exact >= max(self.early_exit_prob, 0.005)
                and (self.beam_width > 1 or p_exact > best_h)
            )
            unhealed = (
                self._probe_unhealed_step1(prompt, cache_prompt=cache_prompt, scale=p_exact)
                if need_unhealed
                else []
            )
            merged = healed + unhealed
            merged.sort(key=lambda c: c.p_cal, reverse=True)
            return merged

        # Multi-token trailing span [u_1, u_2, ...] covering tail_top (len(span_toks) >= 2):
        u1_b = span_toks[0]["bytes"]
        try:
            u1_str = u1_b.decode("utf-8")
        except UnicodeDecodeError:
            return self._probe_unhealed_step1(prompt, cache_prompt=cache_prompt, scale=1.0)

        dist = self._probe_grammar_probs(base_prompt, tail_top, keep_bytes=u1_b, cache_prompt=cache_prompt)
        if not dist:
            return self._probe_unhealed_step1(prompt, cache_prompt=cache_prompt, scale=1.0)

        p_u1_rel = sum(p for _s, b, p in dist if b == u1_b)
        if p_u1_rel <= 0.0:
            min_p = min((p for _s, _b, p in dist), default=1e-4)
            p_u1_rel = min(min_p * 0.5, 1e-4)

        rest_tail = tail_top[len(u1_str):]
        z_split = self._estimate_prefix_mass_raw(base_prompt + u1_str, rest_tail, cache_prompt=cache_prompt)

        healed_ratios: list[tuple[str, float]] = []
        for tok_s, b, p in dist:
            if b != u1_b and b.startswith(tail_b) and len(tok_s) > m_top:
                healed_ratios.append((tok_s, p / p_u1_rel))

        z_denom = sum(r for _s, r in healed_ratios) + z_split
        if z_denom <= 0.0:
            return self._probe_unhealed_step1(prompt, cache_prompt=cache_prompt, scale=1.0)

        healed_multi: list[_Step1Cand] = []
        for tok_s, r in healed_ratios:
            suf = tok_s[m_top:]
            if suf and suf[0] not in "\r\n":
                healed_multi.append(
                    _Step1Cand(suffix=suf, full_token=tok_s, p_cal=_clamp01(r / z_denom), healed_chars=m_top)
                )
        healed_multi.sort(key=lambda c: c.p_cal, reverse=True)
        p_split_mass = _clamp01(z_split / z_denom)
        best_hm = healed_multi[0].p_cal if healed_multi else 0.0

        # If split path still has meaningful probability mass, evaluate smaller backup (e.g. m=1) or unhealed m=0
        sub_cands: list[_Step1Cand] = []
        if p_split_mass >= max(self.early_exit_prob, 0.005) and (self.beam_width > 1 or p_split_mass > best_hm):
            smaller_backups = [b for b in backups[1:] if b[0] < m_top]
            raw_sub = self._discover_step1_candidates(prompt, smaller_backups, cache_prompt=cache_prompt)
            for sc in raw_sub:
                sub_cands.append(
                    _Step1Cand(
                        suffix=sc.suffix,
                        full_token=sc.full_token,
                        p_cal=_clamp01(p_split_mass * sc.p_cal),
                        healed_chars=sc.healed_chars,
                    )
                )

        merged_all = healed_multi + sub_cands
        merged_all.sort(key=lambda c: c.p_cal, reverse=True)
        return merged_all

    # ---------------------------------------------------------------- rollout & ext_bar

    def _sentence_stops(self) -> list[str]:
        return list(dict.fromkeys([*self.stop, "。", "！", "？", "；"]))

    @staticmethod
    def _trim_at_sentence_end(pieces: list[str], lps: list[float]) -> tuple[list[str], list[float]]:
        """Keep only token pieces and logprobs up to the first sentence terminator."""
        if not pieces or len(pieces) != len(lps):
            return pieces, lps
        s_pieces: list[str] = []
        s_lps: list[float] = []
        for piece, lp in zip(pieces, lps):
            if not piece:
                break
            m_end = SENT_END_RE.search(piece)
            if m_end is not None:
                if m_end.start() > 0:
                    s_pieces.append(piece[: m_end.start()])
                    s_lps.append(lp)
                break
            s_pieces.append(piece)
            s_lps.append(lp)
        return s_pieces, s_lps

    def _rollout_single_greedy(
        self,
        prompt: str,
        cache_prompt: bool,
        *,
        prefix: str = "",
        initial_chars: int = 0,
    ) -> _RolledCandidate:
        use_stops = self._sentence_stops() if (self.heal_tokens or self.ext_bar > 0.0) else self.stop
        d = self._raw_completion({
            "prompt": prompt,
            "n_predict": self.n_predict,
            "temperature": 0.0,
            "top_k": 1,
            "n_probs": 1,
            "post_sampling_probs": False,
            "stop": use_stops,
            "cache_prompt": cache_prompt,
            "seed": self.seed,
        })
        raw = d.get("content", "")
        cps = d.get("completion_probabilities", [])
        pieces: list[str] = []
        lps: list[float] = []
        for cp in cps:
            lp = min(0.0, float(cp.get("logprob", float("-inf"))))
            lps.append(lp)
            ts = self._tok_entry_str(cp)
            pieces.append(ts if ts is not None else "")

        if not pieces and raw:
            pieces = [raw]
        sent_pieces, sent_lps = self._trim_at_sentence_end(pieces, lps)
        if not self.heal_tokens and self.ext_bar <= 0.0:
            # Preserve exact baseline lps behavior when running pure A0/W0 baseline
            return _RolledCandidate(
                pred=em.truncate_prediction(raw),
                raw=raw,
                lps=lps,
                pieces=pieces,
                sent_lps=sent_lps,
                sent_pieces=sent_pieces,
                healed_chars=0,
            )
        pred, kept_lps, kept_pieces = self._apply_truncation(
            raw, sent_pieces, sent_lps, prefix=prefix, initial_chars=initial_chars
        )
        return _RolledCandidate(
            pred=pred,
            raw=raw,
            lps=kept_lps,
            pieces=kept_pieces,
            sent_lps=sent_lps,
            sent_pieces=sent_pieces,
            healed_chars=0,
        )

    def _rollout_branch(
        self,
        prompt: str,
        cand: _Step1Cand,
        cache_prompt: bool,
        *,
        allow_staged: bool = True,
        prefix: str = "",
        initial_chars: int = 0,
    ) -> _RolledCandidate:
        lp0 = _safe_log(cand.p_cal)
        m_term = SENT_END_RE.search(cand.suffix)
        if m_term is not None or self.n_predict <= 1:
            raw = cand.suffix
            pieces = [cand.suffix]
            lps = [lp0]
            sent_pieces, sent_lps = self._trim_at_sentence_end(pieces, lps)
            pred, kept_lps, kept_pieces = self._apply_truncation(
                raw, sent_pieces, sent_lps, prefix=prefix, initial_chars=initial_chars
            )
            return _RolledCandidate(
                pred=pred,
                raw=raw,
                lps=kept_lps,
                pieces=kept_pieces,
                sent_lps=sent_lps,
                sent_pieces=sent_pieces,
                healed_chars=cand.healed_chars,
            )

        branch_base = prompt[:-cand.healed_chars] if cand.healed_chars > 0 else prompt
        rollout_prompt = branch_base + cand.full_token
        payload = {
            "prompt": rollout_prompt,
            "temperature": 0.0,
            "top_k": 1,
            "n_probs": 1,
            "post_sampling_probs": False,
            "stop": self._sentence_stops(),
            "cache_prompt": cache_prompt,
            "seed": self.seed,
        }
        # The branch score uses at most four tokens. If the normal confidence
        # cut is already final after four, the rest cannot affect the answer.
        # Otherwise use the full original prompt and budget (no re-tokenizing
        # partial output, including split UTF-8 and punctuation at the edge).
        full = self.n_predict - 1
        staged = allow_staged and cache_prompt and self._inference_cache is not None and self.ext_bar > 0 and full > 3
        for budget in ((3, full) if staged else (full,)):
            d = self._raw_completion({**payload, "n_predict": budget})
            raw = cand.suffix + d.get("content", "")
            pieces, lps = [cand.suffix], [lp0]
            for cp in d.get("completion_probabilities", []):
                lps.append(min(0.0, float(cp.get("logprob", float("-inf")))))
                pieces.append(self._tok_entry_str(cp) or "")
            if budget == full or d.get("stop_type") in ("word", "eos"):
                break
            if len(pieces) == 4 and all(pieces):
                if any(SENT_END_RE.search(p) for p in pieces):
                    break
                # A comma can still be rescued by the next token. Only stop
                # if even a certain continuation would be discarded.
                early, kept, _ = self._apply_truncation(
                    raw, pieces, lps, next_probability=1.0, prefix=prefix, initial_chars=initial_chars,
                    check_boundary=False,
                )
                if len(kept) < len(pieces):
                    head = prefix[-initial_chars:] if initial_chars > 0 else ""
                    if self.dynamic_truncation and self._cut_needs_lookahead(
                        head + "".join(pieces), len(head) + len(early)
                    ):
                        continue
                    break

        sent_pieces, sent_lps = self._trim_at_sentence_end(pieces, lps)
        pred, kept_lps, kept_pieces = self._apply_truncation(
            raw, sent_pieces, sent_lps, prefix=prefix, initial_chars=initial_chars
        )
        return _RolledCandidate(
            pred=pred,
            raw=raw,
            lps=kept_lps,
            pieces=kept_pieces,
            sent_lps=sent_lps,
            sent_pieces=sent_pieces,
            healed_chars=cand.healed_chars,
        )

    def _cut_needs_lookahead(self, text: str, limit: int) -> bool:
        """Can an unseen token change the provisional boundary (e.g. 人 | 工智 + 能)?"""
        if not 0 < limit < len(text):
            return False
        if text[limit - 1].isascii():
            return all(c in "./\\-_:" for c in text[limit:])
        if not all(_HAN_CHAR.fullmatch(c) for c in text[limit - 1:]):
            return False
        start = max(0, len(text) - cw.MAX_WORD_LEN + 1)
        if start >= limit:
            return False
        vocab = self._get_phrase_vocab()
        if not isinstance(vocab, cw.CompactWordSet):
            # No prefix index on custom word sets. Don't scan them on the hot path.
            return True
        return any(vocab.has_longer_prefix(text[i:]) for i in range(start, limit))

    def _apply_truncation(
        self,
        raw: str,
        pieces: list[str],
        lps: list[float],
        *,
        next_probability: float = 0.0,
        memory_backed_len: int = 0,
        prefix: str = "",
        suffix: str = "",
        initial_chars: int = 0,
        check_boundary: bool = True,
    ) -> tuple[str, list[float], list[str]]:
        """Truncate at sentence terminator and apply dynamic progressive confidence/clause/cliff cuts."""
        if not pieces or len(pieces) != len(lps):
            pred_only = em.truncate_prediction(raw)
            return (pred_only, lps, pieces) if pred_only else ("", [], [])
        if self.ext_bar <= 0.0:
            pred_only = em.truncate_prediction("".join(pieces))
            return (pred_only, lps, pieces) if pred_only else ("", [], [])

        dyn = self.dynamic_truncation
        clause_drop_bar = (
            min(0.85, max(self.ext_bar * 2.2, self.ext_bar + 0.37))
            if dyn
            else min(0.85, max(self.ext_bar * 1.8, self.ext_bar + 0.16))
        )
        line_prefix = prefix.rsplit("\n", 1)[-1] if prefix else ""

        # Precompute sentence-trimmed pieces and full line text so context-aware clause checks
        # (`12:30`, `127.0.0.1:18181`, `std::vector`, `65,536`) see exact neighbors across tokens.
        eff_pieces: list[str] = []
        eff_ends: list[bool] = []
        for piece in pieces:
            if not piece:
                break
            m_end = SENT_END_RE.search(piece)
            eff_pieces.append(piece[: m_end.start()] if m_end else piece)
            eff_ends.append(m_end is not None)
            if m_end is not None:
                break
        full_text = "".join(eff_pieces)
        full_ctx = line_prefix + full_text
        ctx_offset = len(line_prefix)

        def _unbacked_violation(eff_len: int, p_tok: float, next_cum: float, prev_p: float, prev_is_clause: bool) -> bool:
            if dyn:
                if eff_len < self.ext_mid_chars:
                    step_bar = self.ext_bar
                    cum_bar = self.ext_cum_short
                elif eff_len < self.ext_long_chars:
                    step_bar = max(self.ext_bar, self.ext_mid_bar)
                    cum_bar = self.ext_cum_mid
                else:
                    step_bar = max(self.ext_bar, self.ext_long_bar)
                    cum_bar = self.ext_cum_long
                if eff_len >= self.ext_max_unbacked_chars and p_tok < self.ext_cap_soft_prob:
                    return True
                if p_tok < step_bar or next_cum < cum_bar:
                    return True
                if (
                    prev_p >= self.cliff_prev_min
                    and p_tok < self.cliff_abs_bar
                    and p_tok < prev_p * self.cliff_ratio
                ):
                    return True
                if prev_is_clause and p_tok < clause_drop_bar:
                    return True
                return False
            if p_tok < self.ext_bar:
                return True
            if prev_is_clause and p_tok < clause_drop_bar:
                return True
            return False

        acc_pieces: list[str] = []
        acc_lps: list[float] = []
        acc_chars = 0
        p_tail_cum = 1.0
        prev_p = 1.0
        was_cut = False

        for i, (eff_piece, had_end) in enumerate(zip(eff_pieces, eff_ends)):
            lp = lps[i]
            if not eff_piece and had_end:
                break
            p_tok = math.exp(lp) if lp > -60.0 else 0.0
            eff_len = initial_chars + acc_chars
            piece_len = len(eff_piece)
            fully_backed = (acc_chars + piece_len) <= memory_backed_len
            straddling = (acc_chars < memory_backed_len) and not fully_backed
            prev_is_clause = bool(
                acc_pieces and acc_pieces[-1] and _is_clause_delim_at(full_ctx, ctx_offset + acc_chars - 1)
            )
            next_cum = p_tail_cum * p_tok if eff_len >= 2 else p_tail_cum

            # Straddling BPE token across `memory_backed_len`: keep backed prefix; test unbacked suffix! (T5)
            if straddling:
                cut = memory_backed_len - acc_chars
                backed_part = eff_piece[:cut]
                unbacked_start_global = ctx_offset + acc_chars + cut
                unbacked_end_global = ctx_offset + acc_chars + piece_len
                if _unbacked_violation(initial_chars + memory_backed_len, p_tok, next_cum, prev_p, prev_is_clause):
                    if backed_part:
                        acc_pieces.append(backed_part)
                        acc_lps.append(lp)
                        acc_chars += len(backed_part)
                    was_cut = True
                    break
                cl_g = _find_clause_delim(full_ctx, unbacked_start_global, unbacked_end_global)
                if cl_g is not None:
                    rel_cl = cl_g - (ctx_offset + acc_chars)
                    after_cl = eff_piece[rel_cl + 1 :]
                    next_p = (
                        math.exp(lps[i + 1])
                        if (i + 1 < len(eff_pieces) and eff_pieces[i + 1] and lps[i + 1] > -60.0)
                        else (next_probability if i + 1 == len(lps) else 0.0)
                    )
                    if (
                        (after_cl and dyn and (p_tok < clause_drop_bar or next_cum < self.ext_cum_mid))
                        or (not after_cl and (next_p < clause_drop_bar or p_tok < self.ext_bar))
                    ):
                        keep_part = eff_piece[:rel_cl]
                        if keep_part:
                            acc_pieces.append(keep_part)
                            acc_lps.append(lp)
                            acc_chars += len(keep_part)
                        was_cut = True
                        break
                p_tail_cum = next_cum
                acc_pieces.append(eff_piece)
                acc_lps.append(lp)
                acc_chars += piece_len
                prev_p = p_tok
                if had_end:
                    break
                continue

            # The composing head and rollout form one suggestion, including a 1 + 1 split.
            if eff_len >= 2 and not fully_backed:
                if _unbacked_violation(eff_len, p_tok, next_cum, prev_p, prev_is_clause):
                    was_cut = True
                    break
            p_tail_cum = next_cum

            # Enforce context-aware clause boundary gate for pure delimiter AND intra-token combos (e.g. "，把", "，但").
            if not fully_backed:
                p_start_g = ctx_offset + acc_chars
                p_end_g = p_start_g + piece_len
                cl_g = _find_clause_delim(full_ctx, p_start_g, p_end_g)
                if cl_g is not None:
                    rel_cl = cl_g - p_start_g
                    # Enforce full clause gate whenever we already have >= 2 chars (including composing `best_head`).
                    # Post-commit 0-char onset gating belongs to `scores["combined"] >= threshold`.
                    if (eff_len + rel_cl) >= 2:
                        next_p = (
                            math.exp(lps[i + 1])
                            if (i + 1 < len(eff_pieces) and eff_pieces[i + 1] and lps[i + 1] > -60.0)
                            else (next_probability if i + 1 == len(lps) else 0.0)
                        )
                        after_cl = eff_piece[rel_cl + 1 :]
                        if after_cl and dyn:
                            if p_tok < clause_drop_bar or (eff_len >= 2 and p_tail_cum < self.ext_cum_mid):
                                before_cl = eff_piece[:rel_cl]
                                if before_cl:
                                    acc_pieces.append(before_cl)
                                    acc_lps.append(lp)
                                    acc_chars += len(before_cl)
                                was_cut = True
                                break
                        elif not after_cl and (next_p < clause_drop_bar or p_tok < self.ext_bar):
                            before_cl = eff_piece[:rel_cl]
                            if before_cl:
                                acc_pieces.append(before_cl)
                                acc_lps.append(lp)
                                acc_chars += len(before_cl)
                            was_cut = True
                            break

            acc_pieces.append(eff_piece)
            acc_lps.append(lp)
            acc_chars += piece_len
            prev_p = p_tok

            if had_end:
                break

        if was_cut and check_boundary and dyn:
            safe = self._safe_phrase_prefix(
                full_text, acc_chars, prefix=line_prefix, suffix=suffix, initial_chars=initial_chars
            )
            if len(safe) < acc_chars:
                self._slice_pieces_to_len(acc_pieces, acc_lps, len(safe))
        elif was_cut and check_boundary:
            self._tidy_truncated_boundary(acc_pieces, acc_lps, prefix=line_prefix, suffix=suffix)

        pred = em.truncate_prediction("".join(acc_pieces))
        if not pred and raw:
            return "", [], []
        return pred, acc_lps, acc_pieces

    def _get_phrase_vocab(self) -> Collection[str]:
        if self._phrase_vocab is None:
            self._phrase_vocab = cw.load_vocab()
        return self._phrase_vocab

    def _safe_phrase_prefix(
        self, full_text: str, limit: int, *, prefix: str = "", suffix: str = "", initial_chars: int = 0
    ) -> str:
        """Retreat to a word boundary in the original proposal, never past the confidence cut."""
        if not full_text or limit <= 0:
            return ""
        line_suf = suffix.split("\r", 1)[0].split("\n", 1)[0]
        if limit < len(full_text):
            left, right = full_text[limit - 1], full_text[limit]
            if _HAN_CHAR.fullmatch(left) and _HAN_CHAR.fullmatch(right):
                vocab = self._get_phrase_vocab()
                # Segment the composing head together with its continuation.
                # In 整理 + 好会议资料, 好 finishes 整理好 even if 好会议 is
                # also a dictionary entry. Coordinates stay relative to the gap.
                head = prefix[-initial_chars:] if initial_chars > 0 else ""
                start = -len(head)
                for word in cw.segment_words(head + full_text, vocab):
                    end = start + len(word)
                    if end > limit:
                        if start == limit or line_suf.startswith(full_text[limit:end]):
                            break
                        # Prefer a complete decomposition, e.g. 明天 / 下午,
                        # even if 明天下 also has its own dictionary entry.
                        parts = [i for i in range(2, len(word)) if word[:i] in vocab]
                        splits = [i for i in parts if word[i:] in vocab]
                        if not parts and start > 0 and word[1:] in vocab:
                            # A standalone modifier before an intact word, e.g. 再 / 提交.
                            parts = [1]
                        limit = max((start + i for i in (splits or parts) if start + i <= limit), default=start)
                        if limit <= 0:
                            return ""
                        break
                    start = end
            elif left.isascii() and right.isascii():
                # A shared stem such as "Client.s" is not a complete file name.
                for match in _IDENTIFIER.finditer(full_text):
                    if match.start() < limit < match.end():
                        if not line_suf.startswith(full_text[limit:match.end()]):
                            limit = match.start()
                        break
        pieces = [full_text[:limit].rstrip()]
        self._tidy_truncated_boundary(pieces, [], prefix=prefix, suffix=line_suf)
        return "".join(pieces).rstrip()

    @staticmethod
    def _slice_pieces_to_len(acc_pieces: list[str], acc_lps: list[float], target_len: int) -> None:
        if target_len <= 0:
            acc_pieces.clear()
            acc_lps.clear()
            return
        cur = 0
        for idx, pc in enumerate(acc_pieces):
            if cur + len(pc) >= target_len:
                take = target_len - cur
                acc_pieces[idx] = pc[:take]
                del acc_pieces[idx + 1 :]
                del acc_lps[idx + 1 :]
                return
            cur += len(pc)

    @staticmethod
    def _tidy_truncated_boundary(
        acc_pieces: list[str],
        acc_lps: list[float],
        *,
        prefix: str = "",
        suffix: str = "",
    ) -> None:
        """Remove unclosed pairs and dangling separators while keeping token scores aligned."""
        line_prefix = prefix.rsplit("\n", 1)[-1].rsplit("\r", 1)[-1] if prefix else ""
        line_suf = suffix.split("\r", 1)[0].split("\n", 1)[0] if suffix else ""
        joined = "".join(acc_pieces)
        if not joined:
            return

        if _PAIRED_TOKEN.search(joined):
            joined = joined[:_balanced_prefix_length(line_prefix, joined, line_suf)].rstrip()

        # Drop dangling separators even in a short result such as 好，.
        while joined and _is_clause_delim_at(line_prefix + joined + line_suf, len(line_prefix) + len(joined) - 1):
            joined = joined[:-1].rstrip()
        CompletionDecoder._slice_pieces_to_len(acc_pieces, acc_lps, len(joined))

    @staticmethod
    def _strip_trailing_clause_delim(acc_pieces: list[str], acc_lps: list[float]) -> None:
        CompletionDecoder._tidy_truncated_boundary(acc_pieces, acc_lps)

    # ---------------------------------------------------------------- scoring & reranking

    _CONSENSUS_RATIO = 0.90
    # A recent-history overlap bonus can separate equally frequent choices
    # even when the user hasn't supplied any new text to resolve the fork.
    _MEMORY_CONSENSUS_RATIO = 0.85
    _STANDALONE_MEMORY_MIN = 0.38

    def _identifier_boundary(self, winner: _RolledCandidate) -> str:
        """Keep an unsupported technical name intact before a speculative Chinese clause."""
        text = winner.pred
        if winner.from_extra or winner.mem_conf or len(winner.pieces) < 2:
            return text
        name = _IDENTIFIER.match(text)
        if not name or name.end() < 2 or not re.search("[A-Za-z]", name[0]):
            return text
        tail = text[name.end():].lstrip()
        if not tail or not _HAN_CHAR.match(tail):
            return text
        # Do not split a token spanning the language boundary. The probability
        # of the first Han token must clear the ordinary long-phrase bar.
        boundary = len(text) - len(tail)
        offset = 0
        for piece, lp in zip(winner.pieces, winner.lps):
            if offset + len(piece) > boundary:
                if offset >= name.end() and math.exp(lp) < self.ext_long_bar:
                    return name[0]
                break
            offset += len(piece)
        return text

    def _shared_phrase(
        self, winner: _RolledCandidate, rivals: set[str], prefix: str, suffix: str, initial_chars: int
    ) -> str:
        limit = min(em.lcp(winner.pred, text) for text in rivals)
        # A safe cut in one continuation can be inside a word in another.
        # Recheck after each rollback, including overlap with a FIM suffix.
        proposals = rivals | {winner.pred}
        while limit >= 2:
            safe = min(
                len(self._safe_phrase_prefix(
                    text, limit, prefix=prefix, suffix=suffix, initial_chars=initial_chars
                ))
                for text in proposals
            )
            safe = len(trim_suffix_overlap(winner.pred[:safe], suffix))
            if safe == limit:
                break
            limit = safe
        text = winner.pred[:limit]
        if len(text.lstrip(" ，,、：:")) >= 2:
            return text
        # A shared single character can finish an existing word. Never
        # return a comma by itself at the start of the next prediction.
        if _HAN_CHAR.fullmatch(text):
            if suffix and winner.healed_chars and text == winner.pred:
                return text
            if 0 < initial_chars <= len(prefix) and prefix[-initial_chars:] + text in self._get_phrase_vocab():
                return text
        return ""

    def _select_phrase(
        self,
        rolled: list[_RolledCandidate],
        rerank_bonus_fn: Callable[[str], float] | None,
        extra_candidates: list[tuple[str, float]] | None,
        *,
        prefix: str,
        suffix: str = "",
        initial_chars: int = 0,
        skipped_starts: tuple[str, ...] = (),
    ) -> tuple[_RolledCandidate, int]:
        """Rank once, then restrict a close contest to a shared, safe phrase."""
        best_by_pred: dict[str, _RolledCandidate] = {}
        for rc in rolled:
            if not rc.pred:
                continue
            if rerank_bonus_fn is not None:
                rc.rerank_bonus = _clamp01(float(rerank_bonus_fn(rc.pred)))
            boost = 0.0 if rc.from_extra else 0.35 * rc.mem_conf
            rc.rank_score = self._candidate_llm_log_score(rc) + self.ngram_weight * rc.rerank_bonus + boost
            prev = best_by_pred.get(rc.pred)
            if prev is None or rc.rank_score > prev.rank_score:
                best_by_pred[rc.pred] = rc

        if not best_by_pred:
            return rolled[0], 0
        winner = max(best_by_pred.values(), key=lambda c: c.rank_score)
        if self.ext_bar <= 0 or not self.dynamic_truncation or not _HAN_CHAR.search(winner.pred):
            return winner, len(best_by_pred)

        # Use a relative margin on each source's own scale. The model prompt
        # contains the retrieved examples, so a high model score for one copy
        # cannot resolve a tie between distinct historical continuations.
        rank_floor = winner.rank_score + math.log(self._CONSENSUS_RATIO)
        rivals = {
            rc.pred for rc in best_by_pred.values()
            if rc is not winner and rc.rank_score >= rank_floor
        }
        if extra_candidates and len(extra_candidates) > 1:
            memories: dict[str, float] = {}
            for t, c in extra_candidates:
                if t and _clamp01(c) >= self._STANDALONE_MEMORY_MIN:
                    proposal = trim_suffix_overlap(em.truncate_prediction(t), suffix)
                    if proposal:
                        memories[proposal] = max(_clamp01(c), memories.get(proposal, 0.0))
            if len(memories) > 1:
                floor = self._MEMORY_CONSENSUS_RATIO * max(memories.values())
                tied = {t for t, c in memories.items() if c >= floor}
                if len(tied) > 1 and any(t[0] == winner.pred[0] for t in tied):
                    rivals.update(tied)

        # Fast dominance can skip a nearly tied second token on absolute
        # probability alone. Use its known text only when it proves divergence.
        # A shorter spelling of the same start is not contrary evidence.
        if not winner.from_extra and winner.mem_conf < self._STANDALONE_MEMORY_MIN:
            for start in skipped_starts:
                if not winner.pred.startswith(start) and not start.startswith(winner.pred):
                    rivals.add(start)

        text = winner.pred
        if rivals:
            text = self._shared_phrase(winner, rivals, prefix, suffix, initial_chars)
        elif not suffix and not initial_chars:
            text = self._identifier_boundary(winner)
        if text != winner.pred:
            winner.pred = text
            self._slice_pieces_to_len(winner.pieces, winner.lps, len(text))
            # A rejected branch must not boost the confidence of a shared
            # opening. Only ordinary probability cuts keep the second-token
            # calibration from the uncut sentence.
            winner.sent_lps = winner.lps.copy()
            winner.sent_pieces = winner.pieces.copy()
            if rerank_bonus_fn is not None and text:
                winner.rerank_bonus = _clamp01(float(rerank_bonus_fn(text)))
        return winner, len(best_by_pred)

    def _candidate_llm_log_score(self, cand: _RolledCandidate) -> float:
        eval_lps = cand.sent_lps if cand.sent_lps else cand.lps
        if not cand.pred or not eval_lps:
            return -30.0
        lp0 = eval_lps[0]
        n2 = min(2, len(eval_lps))
        n4 = min(4, len(eval_lps))
        lp_head2 = sum(eval_lps[:n2]) / n2
        lp_head4 = sum(eval_lps[:n4]) / n4
        return 0.35 * lp0 + 0.40 * lp_head2 + 0.25 * lp_head4

    def _compute_scores(self, cand: _RolledCandidate) -> dict[str, float]:
        if not cand.pred or not cand.lps:
            return {"p_first": 0.0, "gm2": 0.0, "gm_all": 0.0, "combined": 0.0}

        base = em.scores_from_logprobs(cand.lps)
        p_first = _clamp01(base["p_first"])
        gm2 = _clamp01(base["gm2"])
        gm_all = _clamp01(base["gm_all"])

        # Pre-ext_bar sentence-level logprobs keep the 2nd-token continuation coherence signal intact
        s_lps = cand.sent_lps if cand.sent_lps else cand.lps
        s_pieces = cand.sent_pieces if (cand.sent_pieces and len(cand.sent_pieces) == len(s_lps)) else cand.pieces
        gm2_sent = _clamp01(math.exp(sum(s_lps[:2]) / len(s_lps[:2]))) if s_lps else gm2

        # Exact joint probability covering the first 2 new characters (the Bayes-optimal statistic for hit2)
        chars_seen = 0
        lp_char2 = 0.0
        toks_for_2 = 0
        if s_pieces and len(s_pieces) == len(s_lps):
            for piece, lp in zip(s_pieces, s_lps):
                if not piece:
                    continue
                lp_char2 += lp
                chars_seen += len(piece)
                toks_for_2 += 1
                if chars_seen >= 2:
                    break
        else:
            n2 = min(2, len(s_lps))
            lp_char2 = sum(s_lps[:n2])
            toks_for_2 = n2
        p_char2 = _clamp01(math.exp(lp_char2)) if toks_for_2 > 0 else gm2_sent

        # Log-linear geometric blend of 2-token continuation coherence (gm2_sent) and 2-char joint prob (p_char2)
        if gm2_sent > 0.0 and p_char2 > 0.0:
            core = (gm2_sent ** 0.58) * (p_char2 ** 0.42)
        else:
            core = 0.58 * gm2_sent + 0.42 * p_char2

        def apply_odds(p: float, odds_ratio: float) -> float:
            if p <= 0.0 or p >= 1.0 or odds_ratio <= 0.0:
                return _clamp01(p)
            num = p * odds_ratio
            return _clamp01(num / (num + (1.0 - p)))

        # Mid-word token healing odds boost (scales naturally with core so 1-char heals with weak tok_1 stay low)
        if cand.healed_chars > 0:
            first_piece_len = len(s_pieces[0]) if s_pieces else 1
            core = apply_odds(core, 1.30 if first_piece_len >= 2 else 1.12)

        # Causal L2 n-gram bonus odds boost
        if cand.rerank_bonus > 0.0:
            odds_ng = 1.0 + min(0.85, max(0.10, self.ngram_weight * 1.4)) * cand.rerank_bonus
            core = apply_odds(core, odds_ng)

        # L1 personal prefix-memory confidence integration
        if cand.mem_conf > 0.0:
            if not cand.from_extra:
                # Both LLM beam AND personal prefix memory agreed on >= 2 leading chars
                eff_mc = max(0.0, cand.mem_conf - 0.10)
                if eff_mc > 0.0:
                    core = apply_odds(core, 1.0 + 1.5 * eff_mc)
            else:
                core = _clamp01(0.75 * (cand.mem_conf ** 1.4) + 0.25 * core)

        # Tail-coherence safeguard: gently dampen when surviving tail drags overall coherence far below head.
        if len(cand.lps) >= 3 and gm2 > 0.0 and gm_all < 0.55 * gm2:
            tail_ratio = gm_all / (0.55 * gm2)
            core = _clamp01(core * (0.85 + 0.15 * tail_ratio))

        # 1-char predictions cannot reach 2-char savings on >=2-char targets; dampen below high display gates
        if len(cand.pred) < 2:
            core *= 0.20

        return {
            "p_first": p_first,
            "gm2": gm2,
            "gm_all": gm_all,
            "combined": _clamp01(core),
        }

    # ---------------------------------------------------------------- public API

    def _tokenize_special_ids(self, text: str) -> list[int]:
        """Tokenize `text` with `parse_special=True, add_special=False` via `/tokenize`."""
        resp = self._post_json(
            "/tokenize",
            {"content": text, "add_special": False, "parse_special": True},
        )
        raw = resp.get("tokens", [])
        return [int(t["id"] if isinstance(t, dict) else t) for t in raw]

    def get_fim_special_ids(self) -> tuple[int, int, int] | None:
        """Look up `(fim_prefix, fim_suffix, fim_middle)` single special token IDs once."""
        if self._fim_ids_checked:
            return self._fim_ids
        self._fim_ids_checked = True
        if self._transport_mode() != "http":
            return None
        try:
            p_ids = self._tokenize_special_ids(FIM_PREFIX_TOKEN)
            s_ids = self._tokenize_special_ids(FIM_SUFFIX_TOKEN)
            m_ids = self._tokenize_special_ids(FIM_MIDDLE_TOKEN)
            if len(p_ids) == 1 and len(s_ids) == 1 and len(m_ids) == 1:
                self._fim_ids = (p_ids[0], s_ids[0], m_ids[0])
        except Exception:
            self._fim_ids = None
        return self._fim_ids

    def build_fim_token_ids(self, prompt_prefix: str, full_suffix: str) -> list[int] | None:
        """Build true single-token FIM prompt IDs `<|fim_prefix|>pre<|fim_suffix|>suf<|fim_middle|>`."""
        fim_ids = self.get_fim_special_ids()
        if fim_ids is None:
            return None
        pid, sid, mid = fim_ids
        try:
            pre_ids = self._tokenize_special_ids(prompt_prefix) if prompt_prefix else []
            suf_ids = self._tokenize_special_ids(full_suffix) if full_suffix else []
            return [pid, *pre_ids, sid, *suf_ids, mid]
        except Exception:
            return None

    def _run_one_fim_completion(
        self,
        prompt_str: str,
        full_suffix: str,
        line_suffix: str,
        fim_n_predict: int,
        fim_stop: list[str],
        cache_prompt: bool,
        strip_tail: str = "",
        healed_chars: int = 0,
        prefix: str = "",
        initial_chars: int = 0,
    ) -> tuple[_RolledCandidate | None, list[_Step1Cand], float, bool]:
        """Run one FIM completion (with optional left-boundary `strip_tail` healing).

        Returns `(candidate_or_none, step1_cands, fim_close_prob, beam_bridged)`.
        """
        fim_prompt: list[int] | str
        tok_ids = self.build_fim_token_ids(prompt_str, full_suffix) if self._transport_mode() == "http" else None
        if tok_ids is not None:
            fim_prompt = tok_ids
        else:
            fim_prompt = f"{FIM_PREFIX_TOKEN}{prompt_str}{FIM_SUFFIX_TOKEN}{full_suffix}{FIM_MIDDLE_TOKEN}"

        resp = self._raw_completion({
            "prompt": fim_prompt,
            "n_predict": fim_n_predict,
            "temperature": 0.0,
            "top_k": 1,
            "stop": fim_stop,
            "n_probs": 16,
            "cache_prompt": cache_prompt,
            "seed": self.seed,
        })
        raw_content = str(resp.get("content", "") or "")
        cps = resp.get("completion_probabilities", []) or []

        stop_set = {"<|fim_pad|>", "<|endoftext|>", "<|im_end|>", "<|file_sep|>"}
        fim_close_prob = 0.0

        step1_cands: list[_Step1Cand] = []
        if cps:
            cp0 = cps[0]
            entries = cp0.get("top_probs")
            from_lp = False
            if entries is None:
                entries = cp0.get("top_logprobs") or []
                from_lp = True
            tail_mass = 0.0
            parsed_top: list[tuple[str, float]] = []
            for tp in entries:
                tok = self._tok_entry_str(tp)
                if from_lp:
                    p_val = _clamp01(math.exp(float(tp.get("logprob", -30.0))))
                else:
                    p_val = _clamp01(float(tp.get("prob", 0.0)))
                if not strip_tail and p_val > 0.0:
                    if not tok or tok in stop_set or direct_suffix_overlap(tok, line_suffix):
                        fim_close_prob += p_val
                if not tok:
                    continue
                parsed_top.append((tok, p_val))
                if strip_tail and tok.startswith(strip_tail):
                    tail_mass += p_val
            if strip_tail:
                denom = max(tail_mass, 1e-4)
                for tok, p_val in parsed_top:
                    if tok.startswith(strip_tail) and len(tok) > len(strip_tail):
                        step1_cands.append(_Step1Cand(
                            suffix=tok[len(strip_tail):],
                            full_token=tok,
                            p_cal=_clamp01(p_val / denom),
                            healed_chars=healed_chars,
                        ))
            else:
                for tok, p_val in parsed_top:
                    step1_cands.append(_Step1Cand(
                        suffix=tok,
                        full_token=tok,
                        p_cal=p_val,
                        healed_chars=0,
                    ))
        fim_close_prob = _clamp01(fim_close_prob)

        pieces: list[str] = []
        lps: list[float] = []
        for p_entry in cps:
            pieces.append(self._tok_entry_str(p_entry))
            if "logprob" in p_entry:
                lps.append(float(p_entry["logprob"]))
            elif "prob" in p_entry:
                lps.append(_safe_log(float(p_entry["prob"])))
            else:
                lps.append(-30.0)

        # If healing, verify raw output starts with `strip_tail` and strip it cleanly from content + pieces/lps.
        if strip_tail:
            if not raw_content.startswith(strip_tail):
                return None, step1_cands, fim_close_prob, False
            clean_raw = raw_content[len(strip_tail):]
            adj_pieces: list[str] = []
            adj_lps: list[float] = []
            rem_skip = len(strip_tail)
            for pc, lp in zip(pieces, lps):
                if rem_skip <= 0:
                    adj_pieces.append(pc)
                    adj_lps.append(lp)
                elif len(pc) <= rem_skip:
                    rem_skip -= len(pc)
                else:
                    adj_pieces.append(pc[rem_skip:])
                    adj_lps.append(lp)
                    rem_skip = 0
            pieces, lps = adj_pieces, adj_lps
        else:
            clean_raw = raw_content

        trimmed_sent = em.truncate_prediction(clean_raw)
        for st_tok in FIM_STOP_TOKENS:
            if st_tok in trimmed_sent:
                trimmed_sent = trimmed_sent.split(st_tok, 1)[0]

        # Realign sentence-level pieces/lps to `trimmed_sent` before ext_bar truncation.
        sent_pieces: list[str] = []
        sent_lps: list[float] = []
        acc_len = 0
        target_sent_len = len(trimmed_sent)
        for pc, lp in zip(pieces, lps):
            if acc_len >= target_sent_len:
                break
            take = min(len(pc), target_sent_len - acc_len)
            sent_pieces.append(pc[:take])
            sent_lps.append(lp)
            acc_len += take

        # Apply ext_bar truncation (if enabled) before right-boundary overlap trim.
        ext_pred = trimmed_sent
        ext_pieces = sent_pieces
        ext_lps = sent_lps
        if self.ext_bar > 0.0 and sent_pieces and len(sent_pieces) == len(sent_lps):
            ext_pred, ext_lps, ext_pieces = self._apply_truncation(
                clean_raw, sent_pieces, sent_lps, prefix=prefix, suffix=line_suffix, initial_chars=initial_chars
            )

        trimmed_pred = trim_suffix_overlap(ext_pred, line_suffix)
        matched = direct_suffix_overlap(ext_pred[len(trimmed_pred):], line_suffix)
        beam_bridged = matched > 0
        if trimmed_pred and trimmed_pred != ext_pred and self.ext_bar > 0.0 and self.dynamic_truncation:
            tp_pieces = [trimmed_pred]
            tp_lps = [ext_lps[0]] if ext_lps else []
            self._tidy_truncated_boundary(tp_pieces, tp_lps, prefix=prefix, suffix=line_suffix)
            clean = "".join(tp_pieces)
            beam_bridged = beam_bridged and clean == trimmed_pred
            trimmed_pred = clean
        if beam_bridged and not trimmed_pred and (ext_lps or sent_lps):
            # Only a direct overlap supports stopping at the current cursor.
            # A beam that first inserts text can close only that specific gap.
            close_lps = (ext_lps or sent_lps).copy()
            close_pieces = (ext_pieces or sent_pieces).copy()
            self._slice_pieces_to_len(close_pieces, close_lps, matched)
            raw_rc = _RolledCandidate(
                pred=ext_pred[:matched],
                raw=raw_content,
                lps=close_lps,
                pieces=close_pieces,
                sent_lps=close_lps,
                sent_pieces=close_pieces,
                healed_chars=healed_chars,
            )
            raw_comb = self._compute_scores(raw_rc)["combined"]
            if raw_comb > fim_close_prob:
                fim_close_prob = raw_comb
        if not trimmed_pred:
            return None, step1_cands, fim_close_prob, beam_bridged

        # Slice kept_lps / kept_pieces by cumulative piece character length matching `len(trimmed_pred)`.
        kept_pieces: list[str] = []
        kept_lps: list[float] = []
        acc = 0
        need_len = len(trimmed_pred)
        for pc, lp in zip(ext_pieces, ext_lps):
            if acc >= need_len:
                break
            take = min(len(pc), need_len - acc)
            kept_pieces.append(pc[:take])
            kept_lps.append(lp)
            acc += take
        if not kept_lps and sent_lps:
            kept_lps = [sent_lps[0]]
            kept_pieces = [trimmed_pred]

        return (
            _RolledCandidate(
                pred=trimmed_pred,
                raw=raw_content,
                lps=kept_lps,
                pieces=kept_pieces,
                sent_lps=sent_lps if sent_lps else kept_lps,
                sent_pieces=sent_pieces if sent_pieces else kept_pieces,
                healed_chars=healed_chars,
            ),
            step1_cands,
            fim_close_prob,
            beam_bridged,
        )

    def _predict_fim(
        self,
        prompt: str,
        full_suffix: str,
        line_suffix: str,
        rerank_bonus_fn: Callable[[str], float] | None = None,
        extra_candidates: list[tuple[str, float]] | None = None,
        cache_prompt: bool = True,
        t0: float = 0.0,
        prefix: str = "",
        initial_chars: int = 0,
    ) -> dict:
        """Mid-sentence Fill-in-the-Middle decoding with left-boundary healing & overlap trimming."""
        fim_n_predict = min(self.n_predict, 8)
        fim_stop = list(dict.fromkeys([*self.stop, *FIM_STOP_TOKENS]))

        rolled: list[_RolledCandidate] = []
        step1_pool: list[_Step1Cand] = []
        fim_close_prob = 0.0
        bridged_gap: str | None = None

        # 1. Primary unhealed FIM completion
        try:
            rc, s1, cp, bs = self._run_one_fim_completion(
                prompt_str=prompt,
                full_suffix=full_suffix,
                line_suffix=line_suffix,
                fim_n_predict=fim_n_predict,
                fim_stop=fim_stop,
                cache_prompt=cache_prompt,
                prefix=prefix,
                initial_chars=initial_chars,
            )
            step1_pool.extend(s1)
            fim_close_prob = max(fim_close_prob, cp)
            if bs:
                # Capture before memory expansion, reranking and consensus can
                # change the insertion. An empty gap is itself valid evidence.
                bridged_gap = rc.pred if rc is not None else ""
            if rc is not None:
                rolled.append(rc)
        except Exception as exc:
            sys.stderr.write(f"[decoder] FIM error: {type(exc).__name__}: {exc}\n")
            sys.stderr.flush()

        # 2. Left-boundary 1..2 char FIM Token Healing using top-256 unmasked prefix filter
        #    (falls back to L2R top-256 probe when FIM raw tail mass is tiny, e.g. Qwen3-1.7B-Base mid-word splits).
        if self.heal_tokens and prefix and self.vocab is not None and self.vocab.prefix_has_longer:
            for m in (1, 2):
                if len(prefix) < m:
                    continue
                tail = prefix[-m:]
                if "\n" in tail or "\r" in tail or not prompt.endswith(tail):
                    continue
                # Only heal Chinese mid-word splits in FIM mode; ASCII identifier fragments
                # (e.g. `AICompletionClient|.swift`, `--no|-webui`) are handled by IdentifierIndex.
                if not ("\u4e00" <= tail[-1] <= "\u9fff"):
                    continue
                if tail not in self.vocab.prefix_has_longer:
                    continue
                heal_base = prompt[:-m]
                heal_hits: list[tuple[str, float, float]] = []  # (tok, p_raw, p_cal)
                try:
                    fim_h_ids = self.build_fim_token_ids(heal_base, full_suffix) if self._transport_mode() == "http" else None
                    fim_h_prompt: list[int] | str = (
                        fim_h_ids
                        if fim_h_ids is not None
                        else f"{FIM_PREFIX_TOKEN}{heal_base}{FIM_SUFFIX_TOKEN}{full_suffix}{FIM_MIDDLE_TOKEN}"
                    )
                    probes_to_try: list[list[int] | str] = [fim_h_prompt, heal_base]
                    for idx_probe, p_cand in enumerate(probes_to_try):
                        resp_h = self._raw_completion({
                            "prompt": p_cand,
                            "n_predict": 1,
                            "temperature": 1.0,
                            "top_k": 256,
                            "top_p": 1.0,
                            "min_p": 0.0,
                            "n_probs": 256,
                            "post_sampling_probs": True,
                            "stop": fim_stop,
                            "cache_prompt": cache_prompt,
                            "seed": self.seed,
                        })
                        cps_h = resp_h.get("completion_probabilities") or []
                        if not cps_h:
                            continue
                        entries_h = cps_h[0].get("top_probs")
                        from_lp_h = False
                        if entries_h is None:
                            entries_h = cps_h[0].get("top_logprobs") or []
                            from_lp_h = True
                        parsed_h: list[tuple[str, float]] = []
                        tail_mass = 0.0
                        for tp in entries_h:
                            tok = self._tok_entry_str(tp)
                            if not tok or tok[0] in "\r\n":
                                continue
                            pv = _clamp01(math.exp(float(tp.get("logprob", -30.0)))) if from_lp_h else _clamp01(float(tp.get("prob", 0.0)))
                            if pv <= 0.0:
                                continue
                            parsed_h.append((tok, pv))
                            if tok.startswith(tail):
                                tail_mass += pv
                        if tail_mass > 0.0:
                            denom = max(tail_mass, 1e-4)
                            for tok, pv in parsed_h:
                                if tok.startswith(tail) and len(tok) > len(tail):
                                    suf_tok = trim_suffix_overlap(em.truncate_prediction(tok[len(tail):]), line_suffix)
                                    if suf_tok:
                                        heal_hits.append((suf_tok, pv, _clamp01(pv / denom)))
                        # Stop early if FIM probe already found strong raw tail mass (>= 0.01)
                        if idx_probe == 0 and tail_mass >= 0.01 and heal_hits:
                            break
                except Exception as exc:
                    sys.stderr.write(f"[decoder] FIM heal(m={m}) error: {type(exc).__name__}: {exc}\n")
                    sys.stderr.flush()

                if heal_hits:
                    # Prefer highest raw probability (L2R/FIM agreement), keeping calibrated p_cal
                    agg: dict[str, tuple[float, float]] = {}
                    for suf_tok, pv, pcal in heal_hits:
                        prev = agg.get(suf_tok)
                        if prev is None or pv > prev[0]:
                            agg[suf_tok] = (pv, pcal)
                    best_suf, (best_raw, best_pcal) = max(agg.items(), key=lambda kv: (kv[1][0], kv[1][1]))
                    lp_h = _safe_log(max(best_pcal, best_raw))
                    step1_pool.append(_Step1Cand(
                        suffix=best_suf,
                        full_token=tail + best_suf,
                        p_cal=best_pcal,
                        healed_chars=m,
                    ))
                    # Only promote mid-word heal when raw probability is genuinely meaningful (>= 0.01)
                    # or no viable non-punctuation unhealed completion exists.
                    if best_raw >= 0.01 or not rolled:
                        # Remove weak comma/punctuation unhealed guess when completing a split word!
                        rolled = [rc for rc in rolled if rc.pred and rc.pred[0] not in "，,、。；;：:"]
                        rolled.append(_RolledCandidate(
                            pred=best_suf,
                            raw=tail + best_suf,
                            lps=[lp_h],
                            pieces=[best_suf],
                            sent_lps=[lp_h],
                            sent_pieces=[best_suf],
                            healed_chars=m,
                        ))
                        break

        if extra_candidates:
            for raw_mem_text, raw_conf in extra_candidates:
                mem_conf = _clamp01(float(raw_conf))
                mem_sent = em.truncate_prediction(raw_mem_text or "")
                mem_pred = trim_suffix_overlap(mem_sent, line_suffix)
                if not mem_pred or mem_conf <= 0.0:
                    continue
                agreed = False
                need_agree = min(2, len(mem_pred))
                for rc in rolled:
                    if rc.pred and em.lcp(rc.pred, mem_pred) >= need_agree:
                        rc.mem_conf = max(rc.mem_conf, mem_conf)
                        # Unlock longer L1-backed prefix when dynamic truncation cut it short.
                        if (
                            self.ext_bar > 0.0
                            and mem_conf >= 0.45
                            and not rc.from_extra
                            and rc.sent_pieces
                            and len(rc.sent_pieces) == len(rc.sent_lps)
                        ):
                            full_sent = "".join(rc.sent_pieces)
                            agree_len = em.lcp(full_sent, mem_pred)
                            if agree_len > len(rc.pred):
                                new_ext, new_lps, new_pieces = self._apply_truncation(
                                    rc.raw,
                                    rc.sent_pieces,
                                    rc.sent_lps,
                                    memory_backed_len=agree_len,
                                    prefix=prefix,
                                    suffix=line_suffix,
                                    initial_chars=initial_chars,
                                )
                                new_pred = trim_suffix_overlap(new_ext, line_suffix)
                                if new_pred and len(new_pred) > len(rc.pred):
                                    kept_p, kept_l = [], []
                                    acc = 0
                                    for pc, lp in zip(new_pieces, new_lps):
                                        if acc >= len(new_pred):
                                            break
                                        take = min(len(pc), len(new_pred) - acc)
                                        kept_p.append(pc[:take])
                                        kept_l.append(lp)
                                        acc += take
                                    rc.pred = new_pred
                                    rc.pieces = kept_p or [new_pred]
                                    rc.lps = kept_l or ([rc.sent_lps[0]] if rc.sent_lps else rc.lps)
                        if rc.pred == mem_pred:
                            agreed = True
                if agreed:
                    continue
                llm_p1 = 0.0
                for sc in step1_pool:
                    if sc.suffix and (mem_pred.startswith(sc.suffix) or sc.suffix.startswith(mem_pred)):
                        llm_p1 = max(llm_p1, sc.p_cal)
                if mem_conf < self._STANDALONE_MEMORY_MIN and rolled:
                    continue
                eff_p = _clamp01(0.75 * (mem_conf ** 1.4) + 0.25 * llm_p1)
                lp_mem = _safe_log(eff_p)
                rolled.append(_RolledCandidate(
                    pred=mem_pred,
                    raw=mem_pred,
                    lps=[lp_mem],
                    pieces=[mem_pred],
                    sent_lps=[lp_mem],
                    sent_pieces=[mem_pred],
                    healed_chars=0,
                    mem_conf=mem_conf,
                    from_extra=True,
                ))

        if not rolled:
            return {
                "pred": "",
                "raw": "",
                "lps": [],
                "healed_chars": 0,
                "n_candidates": 0,
                "scores": {
                    "p_first": 0.0,
                    "gm2": 0.0,
                    "gm_all": 0.0,
                    "combined": 0.0,
                    "fim_close_prob": round(float(fim_close_prob), 4),
                    "bridged_suffix": bridged_gap == "",
                },
                "wall_ms": (time.perf_counter() - t0) * 1000.0,
            }

        winner, n_candidates = self._select_phrase(
            rolled, rerank_bonus_fn, extra_candidates, prefix=prefix, suffix=line_suffix,
            initial_chars=initial_chars,
        )
        scores = self._compute_scores(winner)
        if winner.healed_chars > 0 and len(winner.pred) == 1 and scores["p_first"] >= 0.50:
            # Completing a mid-word split right before existing suffix text is high-precision
            # even when the missing remainder is a single character (e.g. "配置文|" -> "件").
            scores["combined"] = _clamp01(scores["combined"] * 3.0)
        scores["fim_close_prob"] = round(float(fim_close_prob), 4)
        scores["bridged_suffix"] = bridged_gap == winner.pred
        return {
            "pred": winner.pred,
            "raw": winner.raw,
            "lps": winner.lps,
            "healed_chars": winner.healed_chars,
            "n_candidates": n_candidates,
            "scores": scores,
            "wall_ms": (time.perf_counter() - t0) * 1000.0,
        }

    def predict(
        self,
        prompt: str,
        prefix: str,
        rerank_bonus_fn: Callable[[str], float] | None = None,
        extra_candidates: list[tuple[str, float]] | None = None,
        cache_prompt: bool = True,
        suffix: str = "",
        initial_chars: int = 0,
    ) -> dict:
        t0 = time.perf_counter()

        line_suffix = suffix.split("\r", 1)[0].split("\n", 1)[0] if suffix else ""
        if line_suffix.strip():
            return self._predict_fim(
                prompt=prompt,
                full_suffix=suffix,
                line_suffix=line_suffix,
                rerank_bonus_fn=rerank_bonus_fn,
                extra_candidates=extra_candidates,
                cache_prompt=cache_prompt,
                t0=t0,
                prefix=prefix,
                initial_chars=initial_chars,
            )

        backups = self._find_heal_backups(prompt, prefix)

        # Fast path: single greedy call when no healing backup applies, beam_width == 1, and no extra_candidates
        if not backups and self.beam_width == 1 and not extra_candidates and self.early_exit_prob <= 0.05:
            cand = self._rollout_single_greedy(
                prompt, cache_prompt=cache_prompt, prefix=prefix, initial_chars=initial_chars
            )
            if rerank_bonus_fn is not None and cand.pred:
                cand.rerank_bonus = _clamp01(float(rerank_bonus_fn(cand.pred)))
            scores = self._compute_scores(cand)
            wall_ms = (time.perf_counter() - t0) * 1000.0
            return {
                "pred": cand.pred,
                "raw": cand.raw,
                "lps": cand.lps,
                "healed_chars": 0,
                "n_candidates": 1 if cand.pred else 0,
                "scores": scores,
                "wall_ms": wall_ms,
            }

        step1_pool = self._discover_step1_candidates(prompt, backups, cache_prompt=cache_prompt)

        # Filter out step-1 tokens that immediately hit sentence-end punctuation (yielding empty pred)
        viable_step1 = [
            c for c in step1_pool
            if c.suffix and em.truncate_prediction(c.suffix) != ""
        ]

        best_p1 = viable_step1[0].p_cal if viable_step1 else 0.0
        has_extra = bool(extra_candidates)

        if best_p1 < self.early_exit_prob and not has_extra:
            wall_ms = (time.perf_counter() - t0) * 1000.0
            return {
                "pred": "",
                "raw": "",
                "lps": [],
                "healed_chars": 0,
                "n_candidates": 0,
                "scores": {"p_first": 0.0, "gm2": 0.0, "gm_all": 0.0, "combined": 0.0},
                "wall_ms": wall_ms,
            }

        # Select up to beam_width branches, pruning branches too unlikely to overtake rank-0
        selected_step1: list[_Step1Cand] = []
        skipped_starts: tuple[str, ...] = ()
        if viable_step1 and best_p1 >= self.early_exit_prob:
            # Optional fast dominance short-circuit for interactive daemon latency:
            # when branch 1 already dominates (p1 >= dominance_prob or p1 >= dominance_ratio * p2),
            # skip rolling out secondary branches (~60-80ms saved on GPU).
            p2 = viable_step1[1].p_cal if len(viable_step1) > 1 else 0.0
            dominated = (
                self.fast_dominance
                and self.beam_width >= 2
                and (
                    best_p1 >= self.dominance_prob
                    or (p2 <= 0.0)
                    or (best_p1 >= self.dominance_ratio * p2)
                )
            )
            if dominated:
                selected_step1.append(viable_step1[0])
                if p2 >= self._CONSENSUS_RATIO * best_p1:
                    skipped_starts = tuple(
                        em.truncate_prediction(sc.suffix) for sc in viable_step1[1:]
                        if sc.p_cal >= self._CONSENSUS_RATIO * best_p1
                    )
            else:
                min_ratio = 0.14 * math.exp(-max(0.0, self.ngram_weight - 0.25) * 2.0)
                min_abs = max(0.02, self.early_exit_prob)
                for idx, sc in enumerate(viable_step1):
                    if len(selected_step1) >= self.beam_width:
                        break
                    if idx == 0:
                        selected_step1.append(sc)
                    elif best_p1 >= 0.70 and len(selected_step1) >= 2 and sc.p_cal < 0.15:
                        break
                    elif sc.p_cal >= best_p1 * min_ratio and sc.p_cal >= min_abs:
                        selected_step1.append(sc)

        rolled: list[_RolledCandidate] = [
            self._rollout_branch(
                prompt,
                sc,
                cache_prompt=cache_prompt,
                allow_staged=(not has_extra),
                prefix=prefix,
                initial_chars=initial_chars,
            )
            for sc in selected_step1
        ]

        # Integrate extra_candidates from L1 personal prefix memory
        if extra_candidates:
            for raw_mem_text, raw_conf in extra_candidates:
                mem_conf = _clamp01(float(raw_conf))
                mem_pred = em.truncate_prediction(raw_mem_text or "")
                if not mem_pred or mem_conf <= 0.0:
                    continue
                # Check if an LLM beam already shares >= 2 leading chars (or exact match) with mem_pred
                agreed = False
                need_agree = min(2, len(mem_pred))
                for rc in rolled:
                    if rc.pred and em.lcp(rc.pred, mem_pred) >= need_agree:
                        rc.mem_conf = max(rc.mem_conf, mem_conf)
                        # Unlock longer L1-backed prefix when dynamic truncation cut it short.
                        if (
                            self.ext_bar > 0.0
                            and mem_conf >= 0.45
                            and not rc.from_extra
                            and rc.sent_pieces
                            and len(rc.sent_pieces) == len(rc.sent_lps)
                        ):
                            full_sent = "".join(rc.sent_pieces)
                            agree_len = em.lcp(full_sent, mem_pred)
                            if agree_len > len(rc.pred):
                                new_pred, new_lps, new_pieces = self._apply_truncation(
                                    rc.raw,
                                    rc.sent_pieces,
                                    rc.sent_lps,
                                    memory_backed_len=agree_len,
                                    prefix=prefix,
                                    initial_chars=initial_chars,
                                )
                                if new_pred and len(new_pred) > len(rc.pred):
                                    rc.pred = new_pred
                                    rc.lps = new_lps
                                    rc.pieces = new_pieces
                        if rc.pred == mem_pred:
                            agreed = True
                if agreed:
                    continue
                # Estimate LLM step-1 support for mem_pred from already-probed step1_pool (zero extra HTTP calls)
                llm_p1_support = 0.0
                for sc in step1_pool:
                    if sc.suffix and (mem_pred.startswith(sc.suffix) or sc.suffix.startswith(mem_pred)):
                        llm_p1_support = max(llm_p1_support, sc.p_cal)
                # Only inject standalone extra_candidate if confidence >= 0.38 (high-precision repeat regime)
                # or if LLM has zero viable candidates
                if mem_conf < self._STANDALONE_MEMORY_MIN and rolled:
                    continue
                eff_p = _clamp01(0.72 * (mem_conf ** 1.6) + 0.35 * llm_p1_support)
                lp_mem = _safe_log(eff_p)
                rolled.append(
                    _RolledCandidate(
                        pred=mem_pred,
                        raw=mem_pred,
                        lps=[lp_mem],
                        pieces=[mem_pred],
                        sent_lps=[lp_mem],
                        sent_pieces=[mem_pred],
                        healed_chars=0,
                        mem_conf=mem_conf,
                        from_extra=True,
                    )
                )

        if not rolled:
            wall_ms = (time.perf_counter() - t0) * 1000.0
            return {
                "pred": "",
                "raw": "",
                "lps": [],
                "healed_chars": 0,
                "n_candidates": 0,
                "scores": {"p_first": 0.0, "gm2": 0.0, "gm_all": 0.0, "combined": 0.0},
                "wall_ms": wall_ms,
            }

        winner, n_candidates = self._select_phrase(
            rolled, rerank_bonus_fn, extra_candidates, prefix=prefix,
            initial_chars=initial_chars, skipped_starts=skipped_starts,
        )
        scores = self._compute_scores(winner)
        wall_ms = (time.perf_counter() - t0) * 1000.0

        return {
            "pred": winner.pred,
            "raw": winner.raw,
            "lps": winner.lps,
            "healed_chars": winner.healed_chars,
            "n_candidates": n_candidates,
            "scores": scores,
            "wall_ms": wall_ms,
        }
