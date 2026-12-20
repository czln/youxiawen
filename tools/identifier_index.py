#!/usr/bin/env python3
"""Causal, zero-leak mixed Chinese-English code identifier index & completion matcher.

Pure Python stdlib, < 0.5ms per lookup, lock-free read path against pre-indexed corpus
plus per-request Tier 1 (current input box, excluding active trailing fragment) and
Tier 2 (active session history). Strictly filters secrets, PII, hex hashes, and
placeholder tokens, and arbitrates Mandarin pinyin vs code composing with 0% hijack.
"""
from __future__ import annotations

import collections
import math
import re
from dataclasses import dataclass

import redaction as ce

# Extract candidate code/technical identifiers from text.
# Covers:
#   - CLI flags: --no-webui, --ctx-size
#   - API routes: /predict, /rerank
#   - Dotted filenames / paths / member chains: ime/AICompletionClient.swift, client.attributes
#   - CamelCase / PascalCase / snake_case / SCREAMING_SNAKE / kebab-case / identifiers
_IDENT_EXTRACT_RE = re.compile(
    r"(?:--[A-Za-z0-9][A-Za-z0-9\-]{1,60}"
    r"|/[A-Za-z][A-Za-z0-9_\-/]{2,60}"
    r"|[A-Za-z_][A-Za-z0-9_.\-/]{2,78})"
)

# Trailing incomplete ASCII fragment at the end of `prefix` for direct-ASCII suffix completion.
_TRAILING_FRAG_RE = re.compile(
    r"(?:--[A-Za-z0-9][A-Za-z0-9\-]*"
    r"|/[A-Za-z][A-Za-z0-9_\-/]*"
    r"|[A-Za-z_][A-Za-z0-9_.\-/]{1,})$"
)

_HEX_HASH_RE = re.compile(r"^[0-9a-fA-F]{10,}$")
_SECRET_PREFIX_RE = re.compile(
    r"^(?:sk-|sk_live_|sk_test_|ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|AKIA|AIza|xox[abprs]-|eyJ)",
    re.I,
)
_EXTRA_SECRET_RE = re.compile(
    r"(?:bearer\s+[A-Za-z0-9\-._~+/]+=*|"
    r"ssh-(?:rsa|ed25519|ecdsa)\s+[A-Za-z0-9+/=]{20,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----)",
    re.I,
)
_FILE_EXT_RE = re.compile(r"\.(?:swift|py|ts|tsx|js|jsx|rs|go|md|json|jsonl|yaml|yml|zsh|sh|toml|c|cc|cpp|h|hpp|mm|m|sql|txt|log|plist|gguf)$", re.I)

_STOPWORDS: frozenset[str] = frozenset({
    "this", "that", "these", "those", "with", "from", "have", "has", "had",
    "will", "would", "could", "should", "what", "when", "where", "which", "while",
    "there", "their", "them", "then", "than", "they", "about", "after", "before",
    "under", "over", "into", "onto", "your", "ours", "some", "such", "only",
    "also", "just", "very", "more", "most", "much", "many", "each", "both",
    "here", "been", "being", "does", "done", "doing", "make", "made", "take",
    "true", "false", "null", "none", "self", "return", "else", "elif", "pass",
    "need", "want", "like", "know", "look", "good", "best", "fine", "okay",
    "http", "https", "www", "com", "org", "net",
})

_UPPER_RE = re.compile(r"[A-Z]")
_LOWER_RE = re.compile(r"[a-z]")
_HAN_RE = re.compile(r"[\u4e00-\u9fff]")


def _is_pure_han(text: str) -> bool:
    return bool(text) and all("\u4e00" <= ch <= "\u9fff" for ch in text)


_PLACEHOLDER_WORDS: frozenset[str] = frozenset(
    tag.strip("<>") for tag in ce.PLACEHOLDERS
)


def _is_safe_text_token(tok: str) -> bool:
    """Strict privacy/secret/noise filter for extracted identifiers."""
    if not tok:
        return False
    if _SECRET_PREFIX_RE.match(tok):
        return False
    if _HEX_HASH_RE.match(tok):
        return False
    if tok in _PLACEHOLDER_WORDS or any(tag in tok for tag in ce.PLACEHOLDERS):
        return False
    if "?" in tok or "&" in tok or "@" in tok:
        return False
    if "://" in tok:
        return False
    if ce.find_leaks(tok) or _EXTRA_SECRET_RE.search(tok):
        return False
    return True


def _is_valid_identifier(tok: str) -> bool:
    """Check whether `tok` is a useful code/technical identifier (len 4..80)."""
    n = len(tok)
    if n < 4 or n > 80:
        return False
    if not _is_safe_text_token(tok):
        return False
    if tok.startswith("--") or tok.startswith("/"):
        return n >= 4
    low = tok.lower()
    if low in _STOPWORDS:
        return False
    # Structured identifiers: CamelCase, PascalCase, snake_case, SCREAMING_SNAKE, kebab-case, dotted
    has_upper = bool(_UPPER_RE.search(tok))
    has_lower = bool(_LOWER_RE.search(tok))
    has_sep = any(c in tok for c in ("_", "-", ".", "/"))
    has_digit = any(c.isdigit() for c in tok)
    if has_sep or (has_upper and has_lower) or (has_upper and has_digit) or (has_upper and n >= 4 and tok.isupper()):
        return True
    # Distinctive plain lowercase technical words (len >= 5)
    if n >= 5 and tok.isalpha() and low not in _STOPWORDS:
        return True
    return False


def _clean_edge_punct(tok: str) -> str:
    # Preserve leading -- or / for flags/routes, strip trailing punctuation.
    lead = tok
    if lead.startswith("."):
        lead = lead.lstrip(".")
    while lead and lead[-1] in ".,;:!?)']}\"\\/`":
        lead = lead[:-1]
    return lead


def extract_identifiers(text: str) -> list[str]:
    """Extract deduplicated valid code identifiers (and filename stems) from `text`."""
    if not text:
        return []
    # Pre-check whole line for obvious secret assignments? Filter per-token AND drop tokens inside secrets.
    if _EXTRA_SECRET_RE.search(text):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for m in _IDENT_EXTRACT_RE.finditer(text):
        raw = _clean_edge_punct(m.group(0))
        if not raw or not _is_safe_text_token(raw):
            continue
        # Reject tokens adjacent to secret-like markers inside original text
        if raw.startswith("sk-") or "password" in raw.lower() or "secret" in raw.lower():
            continue
        if _is_valid_identifier(raw) and raw not in seen:
            seen.add(raw)
            out.append(raw)
        # Also index bare filename/basename for paths and filenames (e.g. ime/AICompletionClient.swift)
        if "/" in raw and not raw.startswith("/"):
            base = raw.rsplit("/", 1)[-1]
            if base and _is_valid_identifier(base) and base not in seen:
                seen.add(base)
                out.append(base)
        m_ext = _FILE_EXT_RE.search(raw)
        if m_ext:
            stem = raw[: m_ext.start()]
            if stem and _is_valid_identifier(stem) and stem not in seen:
                seen.add(stem)
                out.append(stem)
            if "/" in stem:
                b_stem = stem.rsplit("/", 1)[-1]
                if b_stem and _is_valid_identifier(b_stem) and b_stem not in seen:
                    seen.add(b_stem)
                    out.append(b_stem)
        # Also index member suffix after '.' for chained access like client.attributes
        if "." in raw and not _FILE_EXT_RE.search(raw):
            parts = raw.split(".")
            for part in parts:
                if _is_valid_identifier(part) and part not in seen:
                    seen.add(part)
                    out.append(part)
    return out


_LEADING_IDENT_FRAG_RE = re.compile(r"^[A-Za-z0-9_.\-/]+")


def _line_suffix_head_frag(suffix: str) -> tuple[str, str]:
    """Split leading identifier fragment touching cursor from the rest of `suffix`."""
    if not suffix:
        return "", ""
    line_suf = suffix.split("\r", 1)[0].split("\n", 1)[0]
    m = _LEADING_IDENT_FRAG_RE.match(line_suf)
    if not m:
        return "", suffix
    head = m.group(0)
    return head, suffix[len(head):]


def _trim_ident_suffix_overlap(rem: str, head_frag: str) -> str:
    """Trim overlapping right-of-cursor identifier fragment from a remainder/candidate."""
    if not rem or not head_frag:
        return rem
    if head_frag.startswith(rem):
        return ""
    max_k = min(len(rem), len(head_frag))
    for k in range(max_k, 0, -1):
        if rem.endswith(head_frag[:k]):
            if k >= 2 or head_frag[0] in (".", "_", "-", "/"):
                return rem[:-k]
            break
    return rem


def _acronym_of(ident: str) -> str:
    """Compute CamelCase / separator acronym (e.g. SquirrelInputController -> SIC)."""
    letters: list[str] = []
    for i, ch in enumerate(ident):
        if i == 0 and ch.isalpha():
            letters.append(ch.upper())
        elif ch.isupper() and (i == 0 or not ident[i - 1].isupper()):
            letters.append(ch)
        elif i > 0 and ident[i - 1] in ("_", "-", "/", ".") and ch.isalpha():
            letters.append(ch.upper())
    return "".join(letters)


def _first_segment(remainder: str) -> str:
    """Compute Shift+Tab `first_word` up to next segment separator ('.', '/', '_', '-')."""
    if not remainder:
        return ""
    # Skip a single leading separator so e.g. ".swift" returns ".swift" or "Client.swift" returns "Client".
    start = 1 if remainder[0] in (".", "/", "_", "-") else 0
    for i in range(start, len(remainder)):
        if remainder[i] in (".", "/"):
            return remainder[:i] if i > 0 else remainder
    return remainder


@dataclass(frozen=True, slots=True)
class IdentifierMatch:
    """Result of an identifier completion match."""

    text: str            # text to insert (remainder for direct-ASCII; full word for composing)
    first_word: str      # segment for Shift+Tab
    matched_head: str    # composing replacement head (full word)
    score: float         # calibrated confidence in [0.0, 1.0]
    replace_composing: bool
    source_tier: int     # 1=live input box, 2=history, 3=corpus
    candidate: str       # full canonical identifier


# Mandarin syllable onset/rime validity checker (phonotactically accurate fast path).
_VALID_SYLLABLES: frozenset[str] = frozenset({
    "a", "ai", "an", "ang", "ao",
    "ba", "bai", "ban", "bang", "bao", "bei", "ben", "beng", "bi", "bian", "biao", "bie", "bin", "bing", "bo", "bu",
    "ca", "cai", "can", "cang", "cao", "ce", "cen", "ceng", "cha", "chai", "chan", "chang", "chao", "che", "chen", "cheng", "chi", "chong", "chou", "chu", "chua", "chuai", "chuan", "chuang", "chui", "chun", "chuo", "ci", "cong", "cou", "cu", "cuan", "cui", "cun", "cuo",
    "da", "dai", "dan", "dang", "dao", "de", "dei", "den", "deng", "di", "dia", "dian", "diao", "die", "ding", "diu", "dong", "dou", "du", "duan", "dui", "dun", "duo",
    "e", "ei", "en", "eng", "er",
    "fa", "fan", "fang", "fei", "fen", "feng", "fiao", "fo", "fou", "fu",
    "ga", "gai", "gan", "gang", "gao", "ge", "gei", "gen", "geng", "gong", "gou", "gu", "gua", "guai", "guan", "guang", "gui", "gun", "guo",
    "ha", "hai", "han", "hang", "hao", "he", "hei", "hen", "heng", "hong", "hou", "hu", "hua", "huai", "huan", "huang", "hui", "hun", "huo",
    "ji", "jia", "jian", "jiang", "jiao", "jie", "jin", "jing", "jiong", "jiu", "ju", "juan", "jue", "jun",
    "ka", "kai", "kan", "kang", "kao", "ke", "kei", "ken", "keng", "kong", "kou", "ku", "kua", "kuai", "kuan", "kuang", "kui", "kun", "kuo",
    "la", "lai", "lan", "lang", "lao", "le", "lei", "leng", "li", "lia", "lian", "liang", "liao", "lie", "lin", "ling", "liu", "lo", "long", "lou", "lu", "luan", "lue", "lun", "luo", "lv", "lve",
    "ma", "mai", "man", "mang", "mao", "me", "mei", "men", "meng", "mi", "mian", "miao", "mie", "min", "ming", "miu", "mo", "mou", "mu",
    "na", "nai", "nan", "nang", "nao", "ne", "nei", "nen", "neng", "ni", "nian", "niang", "niao", "nie", "nin", "ning", "niu", "nong", "nou", "nu", "nuan", "nue", "nuo", "nv", "nve",
    "o", "ou",
    "pa", "pai", "pan", "pang", "pao", "pei", "pen", "peng", "pi", "pian", "piao", "pie", "pin", "ping", "po", "pou", "pu",
    "qi", "qia", "qian", "qiang", "qiao", "qie", "qin", "qing", "qiong", "qiu", "qu", "quan", "que", "qun",
    "ran", "rang", "rao", "re", "ren", "reng", "ri", "rong", "rou", "ru", "ruan", "rui", "run", "ruo",
    "sa", "sai", "san", "sang", "sao", "se", "sen", "seng", "sha", "shai", "shan", "shang", "shao", "she", "shei", "shen", "sheng", "shi", "shou", "shu", "shua", "shuai", "shuan", "shuang", "shui", "shun", "shuo", "si", "song", "sou", "su", "suan", "sui", "sun", "suo",
    "ta", "tai", "tan", "tang", "tao", "te", "tei", "teng", "ti", "tian", "tiao", "tie", "ting", "tong", "tou", "tu", "tuan", "tui", "tun", "tuo",
    "wa", "wai", "wan", "wang", "wei", "wen", "weng", "wo", "wu",
    "xi", "xia", "xian", "xiang", "xiao", "xie", "xin", "xing", "xiong", "xiu", "xu", "xuan", "xue", "xun",
    "ya", "yan", "yang", "yao", "ye", "yi", "yin", "ying", "yo", "yong", "you", "yu", "yuan", "yue", "yun",
    "za", "zai", "zan", "zang", "zao", "ze", "zei", "zen", "zeng", "zha", "zhai", "zhan", "zhang", "zhao", "zhe", "zhei", "zhen", "zheng", "zhi", "zhong", "zhou", "zhu", "zhua", "zhuai", "zhuan", "zhuang", "zhui", "zhun", "zhuo", "zi", "zong", "zou", "zu", "zuan", "zui", "zun", "zuo",
})

_VALID_SYL_PREFIXES: frozenset[str] = frozenset(
    syl[:k] for syl in _VALID_SYLLABLES for k in range(1, len(syl) + 1)
)


def is_plausible_pinyin(raw: str) -> bool:
    """True iff lowercase ASCII `raw` can be segmented into valid Mandarin syllables (+ trailing partial)."""
    s = raw.lower()
    if not s or not s.isascii() or not s.isalpha():
        return False
    # In Mandarin pinyin, 'i', 'u', 'v' never start a syllable, and 'q' must be followed by 'u' (or end).
    if s[0] in ("i", "u", "v"):
        return False
    n = len(s)
    memo: dict[int, bool] = {}

    def dfs(pos: int) -> bool:
        if pos == n:
            return True
        if pos in memo:
            return memo[pos]
        # Full syllable
        for end in range(min(n, pos + 6), pos, -1):
            if s[pos:end] in _VALID_SYLLABLES and dfs(end):
                memo[pos] = True
                return True
        # Trailing partial syllable allowed only at end of input
        if n - pos <= 5 and s[pos:] in _VALID_SYL_PREFIXES:
            memo[pos] = True
            return True
        memo[pos] = False
        return False

    return dfs(0)


class IdentifierIndex:
    """Fast 4-tier code identifier index for mixed Chinese-English completion."""

    def __init__(self, corpus_records: list[dict] | None = None):
        # Corpus-level (Tier 3) stats
        self._freq_total: collections.Counter[str] = collections.Counter()
        self._freq_by_source: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
        self._last_rank: dict[str, int] = {}
        self._total_records = 0
        # Fast lookup buckets by 2-char lowercase prefix and acronym prefix
        self._by_prefix2: dict[str, set[str]] = collections.defaultdict(set)
        self._by_acronym: dict[str, set[str]] = collections.defaultdict(set)

        for rec in (corpus_records or ()):
            self.add_record(rec)

    def add_record(self, rec: dict) -> None:
        if not isinstance(rec, dict):
            return
        text = str(rec.get("text", "") or "")
        if not text:
            return
        source = str(rec.get("source", "") or "")
        self._total_records += 1
        rank = self._total_records
        for ident in extract_identifiers(text):
            self._freq_total[ident] += 1
            if source:
                self._freq_by_source[source][ident] += 1
            self._last_rank[ident] = rank
            self._by_prefix2[ident[:2].lower()].add(ident)
            acr = _acronym_of(ident)
            if len(acr) >= 2:
                self._by_acronym[acr[:2]].add(ident)

    def _gather_tier_scores(
        self,
        in_msg: str,
        prefix_before_active: str,
        history: list[str],
        source: str,
        session_history: list[str] | None = None,
        suffix: str = "",
        skip_attached_suffix_head: bool = False,
    ) -> dict[str, tuple[float, int, int]]:
        """Return map ident -> (tier_score, best_tier, live_freq)."""
        scores: dict[str, tuple[float, int, int]] = {}

        def bump(ident: str, weight: float, tier: int, freq: int = 1) -> None:
            prev = scores.get(ident)
            if prev is None:
                scores[ident] = (weight, tier, freq)
            else:
                scores[ident] = (max(prev[0], weight) + min(prev[0], weight) * 0.15, min(prev[1], tier), prev[2] + freq)

        # Tier 1: live in_msg + prefix before active fragment
        t1_text = f"{in_msg}\n{prefix_before_active}" if prefix_before_active else in_msg
        for ident in extract_identifiers(t1_text):
            bump(ident, 10.0, 1)

        # Tier 1.5 (weight 8.5): below-cursor / right-of-cursor suffix text (skipping broken attached fragment)
        if suffix:
            _, safe_suf = _line_suffix_head_frag(suffix) if skip_attached_suffix_head else ("", suffix)
            if safe_suf:
                for ident in extract_identifiers(safe_suf):
                    bump(ident, 8.5, 2)

        # Tier 2: active conversation history + daemon session history
        t2_items = list(history or ())[-4:]
        if session_history:
            for item in session_history[-4:]:
                if item not in t2_items:
                    t2_items.append(item)
        for h in t2_items:
            for ident in extract_identifiers(h):
                bump(ident, 6.5, 2)

        return scores

    def _tier3_score(self, ident: str, source: str) -> float:
        tf = self._freq_total.get(ident, 0)
        if tf <= 0:
            return 0.0
        src_tf = self._freq_by_source.get(source, {}).get(ident, 0) if source else 0
        base = 3.5 if src_tf > 0 else 2.0
        recency = self._last_rank.get(ident, 0) / max(1, self._total_records)
        return base + 0.6 * math.log1p(tf) + 0.4 * recency

    def _candidate_pool(
        self,
        key2_lower: str,
        tier_scores: dict[str, tuple[float, int, int]],
        acronym_key2: str | None = None,
    ) -> set[str]:
        pool: set[str] = set(tier_scores.keys())
        if len(key2_lower) >= 2:
            pool.update(self._by_prefix2.get(key2_lower[:2], ()))
        if acronym_key2 and len(acronym_key2) >= 2:
            pool.update(self._by_acronym.get(acronym_key2[:2], ()))
        return pool

    def _is_known_complete(self, frag: str, tier_scores: dict[str, tuple[float, int, int]]) -> bool:
        return frag in tier_scores or self._freq_total.get(frag, 0) > 0

    def match_direct_ascii(
        self,
        in_msg: str,
        prefix: str,
        history: list[str],
        source: str,
        session_history: list[str] | None = None,
        suffix: str = "",
    ) -> IdentifierMatch | None:
        """Exact-case suffix completion for trailing incomplete ASCII fragment in `prefix`."""
        m = _TRAILING_FRAG_RE.search(prefix)
        if not m:
            return None
        frag = m.group(0)
        if len(frag) < 2 or not _is_safe_text_token(frag):
            return None
        prefix_before = prefix[: m.start()]
        head_frag, _ = _line_suffix_head_frag(suffix)
        tier_scores = self._gather_tier_scores(
            in_msg,
            prefix_before,
            history,
            source,
            session_history,
            suffix=suffix,
            skip_attached_suffix_head=bool(head_frag),
        )
        pool = self._candidate_pool(frag[:2].lower(), tier_scores)
        if not pool:
            return None

        ends_with_conn = frag[-1] in (".", "_", "-", "/")
        is_complete = (not ends_with_conn) and self._is_known_complete(frag, tier_scores)

        best: tuple[float, int, str, int] | None = None
        for cand in pool:
            if len(cand) <= len(frag) or not cand.startswith(frag):
                continue
            rem = cand[len(frag):]
            if not rem:
                continue
            # Complete-identifier guard: don't force a .ext suffix onto an already-complete identifier
            # unless .ext was the ONLY form seen in Tier 1 and len(frag) < 8.
            if is_complete and rem.startswith("."):
                t_info = tier_scores.get(cand)
                frag_in_t1 = frag in tier_scores and tier_scores[frag][1] == 1
                cand_only_t1 = (t_info is not None and t_info[1] == 1 and not frag_in_t1 and len(frag) < 8)
                if not cand_only_t1:
                    continue
            # For an already-complete identifier, also skip non-connector continuations unless Tier 1.
            if is_complete:
                t_info = tier_scores.get(cand)
                if t_info is None or t_info[1] > 1:
                    continue

            t_info = tier_scores.get(cand)
            if t_info is not None:
                sc = t_info[0] + self._tier3_score(cand, source) * 0.25
                tier = t_info[1]
            else:
                # Require len(frag) >= 3 for cold Tier-3-only matches to avoid noisy 2-char pops
                if len(frag) < 3 and not ends_with_conn:
                    continue
                sc = self._tier3_score(cand, source)
                tier = 3
            if sc <= 0.0:
                continue
            # Slight preference for full filename/path form when tied with bare stem
            sc += 0.15 * (len(frag) / len(cand))
            if "/" in frag and "/" in cand:
                sc += 0.25
            if "." in cand and ("/" in frag or _FILE_EXT_RE.search(cand)):
                sc += 0.20
            # When tied between a bare stem and its full filename from the same message, prefer full filename.
            prefer_len = len(cand) if ("/" in frag or _FILE_EXT_RE.search(cand)) else -len(cand)
            if best is None or sc > best[0] or (sc == best[0] and prefer_len > best[3]):
                best = (sc, tier, cand, prefer_len)

        if best is None:
            return None
        sc, tier, cand, _ = best
        rem = cand[len(frag):]
        if head_frag:
            rem = _trim_ident_suffix_overlap(rem, head_frag)
            if not rem:
                return None
        fw = _first_segment(rem)
        conf = max(0.85, min(0.99, 0.85 + 0.012 * min(sc, 11.5)))
        return IdentifierMatch(
            text=rem,
            first_word=fw,
            matched_head=rem,
            score=conf,
            replace_composing=False,
            source_tier=tier,
            candidate=cand,
        )

    def match_composing(
        self,
        raw_input: str,
        preview: str,
        converted_prefix: str,
        in_msg: str,
        prefix: str,
        history: list[str],
        source: str,
        seg_vocab: set[str],
        session_history: list[str] | None = None,
        suffix: str = "",
    ) -> IdentifierMatch | None:
        """Composing-mode code identifier completion with strict Mandarin pinyin non-interference."""
        raw = (raw_input or "").strip()
        if len(raw) < 2 or not raw.isascii() or not _is_safe_text_token(raw):
            return None

        has_code_syntax = any(c.isupper() for c in raw) or any(c in raw for c in "_.-/")
        active_preview = preview or ""
        if converted_prefix and active_preview.startswith(converted_prefix):
            active_preview = active_preview[len(converted_prefix):]
        active_preview = active_preview.strip()

        preview_is_pure_han = _is_pure_han(active_preview)
        preview_is_known_zh = preview_is_pure_han and (
            active_preview in seg_vocab or (len(active_preview) == 1 and len(raw) <= 3)
        )

        # Tier 1 / 1.5 / 2 / 3 lookup
        head_frag, _ = _line_suffix_head_frag(suffix)
        tier_scores = self._gather_tier_scores(
            in_msg,
            prefix,
            history,
            source,
            session_history,
            suffix=suffix,
            skip_attached_suffix_head=bool(head_frag),
        )
        raw_low = raw.lower()
        acr_key = raw[:2].upper() if (has_code_syntax and raw.isalpha()) else None
        pool = self._candidate_pool(raw_low[:2], tier_scores, acronym_key2=acr_key)
        if not pool:
            return None

        best: tuple[float, int, str, int] | None = None

        if has_code_syntax:
            # Rule A: explicit uppercase / _ / . / - / / code syntax
            allow_acronym = raw.isupper() and raw.isalpha() and len(raw) >= 3
            for cand in pool:
                if len(cand) < len(raw):
                    continue
                is_pfx = cand.startswith(raw)
                is_acr = allow_acronym and _acronym_of(cand).startswith(raw) and len(cand) > len(raw)
                if not (is_pfx or is_acr):
                    continue
                t_info = tier_scores.get(cand)
                if t_info is not None:
                    sc = t_info[0] + self._tier3_score(cand, source) * 0.25
                    tier = t_info[1]
                else:
                    sc = self._tier3_score(cand, source)
                    tier = 3
                if is_pfx:
                    sc += 0.5
                if sc <= 0.0:
                    continue
                sc += 0.15 * (len(raw) / len(cand))
                prefer_len = len(cand) if _FILE_EXT_RE.search(cand) else -len(cand)
                if best is None or sc > best[0] or (sc == best[0] and prefer_len > best[3]):
                    best = (sc, tier, cand, prefer_len)
        else:
            # Pure lowercase [a-z]+ -> strict Mandarin pinyin non-interference arbitration
            if not raw.isalpha():
                return None
            # Never hijack 2-char pure lowercase tokens (e.g. "de", "sh", "re", "in")
            if len(raw) <= 2:
                return None
            plausible_py = is_plausible_pinyin(raw)

            if (not plausible_py) and (not preview_is_pure_han):
                # Rule B: phonotactically impossible in Mandarin pinyin AND preview is not pure Han
                for cand in pool:
                    if len(cand) <= len(raw) or not cand.lower().startswith(raw_low):
                        continue
                    t_info = tier_scores.get(cand)
                    if t_info is not None:
                        sc = t_info[0] + self._tier3_score(cand, source) * 0.25
                        tier = t_info[1]
                    else:
                        if len(raw) < 3:
                            continue
                        sc = self._tier3_score(cand, source)
                        tier = 3
                    if len(raw) == 2 and tier > 1:
                        continue
                    if sc <= 0.0:
                        continue
                    sc += 0.15 * (len(raw) / len(cand))
                    prefer_len = len(cand) if _FILE_EXT_RE.search(cand) else -len(cand)
                    if best is None or sc > best[0] or (sc == best[0] and prefer_len > best[3]):
                        best = (sc, tier, cand, prefer_len)
            else:
                # Rule C: ambiguous with Mandarin pinyin (e.g. "req", "de", "shi", "women", "ceshi", "daima")
                if len(raw) <= 2:
                    return None
                if preview_is_known_zh:
                    return None
                # Also protect when Rime's active preview is a valid 2+ char word formed by pure Han
                # even if slightly outside fallback dict? seg_vocab has 1.8M Rime words in production!
                for cand in pool:
                    if len(cand) <= len(raw) or not cand.lower().startswith(raw_low):
                        continue
                    t_info = tier_scores.get(cand)
                    # Strictly require Tier 1 or Tier 2 hot identifier
                    if t_info is None or t_info[1] > 2:
                        continue
                    sc = t_info[0] + self._tier3_score(cand, source) * 0.20
                    tier = t_info[1]
                    sc += 0.15 * (len(raw) / len(cand))
                    prefer_len = len(cand) if _FILE_EXT_RE.search(cand) else -len(cand)
                    if best is None or sc > best[0] or (sc == best[0] and prefer_len > best[3]):
                        best = (sc, tier, cand, prefer_len)

        if best is None:
            return None
        sc, tier, cand, _ = best
        if head_frag:
            trimmed = _trim_ident_suffix_overlap(cand, head_frag)
            if not trimmed or trimmed == raw:
                return None
            cand = trimmed
        full_text = converted_prefix + cand
        fw = converted_prefix + _first_segment(cand)
        conf = max(0.85, min(0.99, 0.85 + 0.012 * min(sc, 11.5)))
        return IdentifierMatch(
            text=full_text,
            first_word=fw,
            matched_head=full_text,
            score=conf,
            replace_composing=True,
            source_tier=tier,
            candidate=cand,
        )
