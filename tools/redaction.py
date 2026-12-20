"""Shared sensitive-data filters. No corpus readers or storage access."""
from __future__ import annotations

import collections
import re

# ---------------------------------------------------------------- redaction

def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


_KEY_PATTERNS = [
    r"sk-[A-Za-z0-9_\-]{16,}",
    r"sk-ant-[A-Za-z0-9_\-]{16,}",
    r"gh[pousr]_[A-Za-z0-9]{20,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"AKIA[0-9A-Z]{16}",
    r"AIza[0-9A-Za-z_\-]{30,}",
    r"xox[abprs]-[A-Za-z0-9\-]{10,}",
    r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",  # JWT
    r"(?<![A-Za-z0-9])[A-Fa-f0-9]{32,}(?![A-Za-z0-9])",  # long hex
    r"(?<![A-Za-z0-9+/])(?=[A-Za-z0-9+/]*\d)(?=[A-Za-z0-9+/]*[A-Z])(?=[A-Za-z0-9+/]*[a-z])[A-Za-z0-9+/]{40,}={0,2}",  # base64-ish
]
KEY_RE = re.compile("|".join(f"(?:{p})" for p in _KEY_PATTERNS))
ID_RE = re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)")
CARD_RE = re.compile(r"(?<!\d)(?:\d[ -]?){15,18}\d(?!\d)")
PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d(?:-\d{4}-\d{4}|\s\d{4}\s\d{4}|\d{8})(?!\d)")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
URL_RE = re.compile(r"https?://[^\s，。、“”‘’（）()<>\]\[]+")
IP_RE = re.compile(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])")
_CRED_PREFIX = (
    r"(?:api|access|auth|refresh|bearer|id|session|csrf|oauth|bot|github|gh|hf|openai|anthropic|"
    r"slack|jwt|user|admin|service|app|db|database|master|root|login|ssh|tls|ssl|webhook|signing|"
    r"client|private|secret)"
)
_ENG_SECRET_KEY = (
    rf"(?<![A-Za-z0-9_])(?:[A-Za-z0-9_]*(?:password|passwd|passphrase|secret)"
    rf"|(?:{_CRED_PREFIX}[_-]?){{1,2}}(?:token|key)"
    rf"|(?:{_CRED_PREFIX}[_-]?)?pwd|token)(?![A-Za-z0-9_])"
)
_CN_SECRET_KEY = r"(?:密码|口令|密钥|秘钥|令牌)"
_QUOTE_CLOSE = {'"': '"', "'": "'", "“": "”", "‘": "’", "＂": "＂", "＇": "＇"}
_QUOTES = "".join(dict.fromkeys((*_QUOTE_CLOSE, *_QUOTE_CLOSE.values())))
_SECRET_ASSIGNMENT = (
    rf"[{_QUOTES}]?(?:{_ENG_SECRET_KEY}|{_CN_SECRET_KEY})[{_QUOTES}]?\s*"
    # 是 may also begin a question about a key, e.g. "token是否支持API".
    r"(?:[:：=＝为]|是(?!否[\u4e00-\u9fff]|什么[?？]))\s*"
)
# An escape consumes exactly one following character, including a newline.
# Stop only at the paired closing quote or the end of the entire input. The
# alternatives are disjoint so an unterminated string cannot cause backtracking
# over different partitions of the same sequence of escapes.
_QUOTED_SECRET_VAL = "|".join(
    rf"{opening}(?:\\[\s\S]|[^{closing}\\])+(?:{closing}|\\?\Z)"
    for opening, closing in _QUOTE_CLOSE.items()
)
# Inside an unquoted value, punctuation (including quotes and braces) is data.
# Stop at the next assignment or a new prose clause. Consuming the next key
# would expose its quoted value, e.g. token=abc|password="two words".
_PLAIN_CHAR = rf"(?:[A-Za-z0-9_]|(?![,;，。；、][\u4e00-\u9fff])[^\sA-Za-z0-9_](?!{_SECRET_ASSIGNMENT}))"
# Require a non-quote start, three characters and an alphanumeric for "密码是什么？".
_UNQUOTED_SECRET_VAL = rf"(?![{_QUOTES}])(?={_PLAIN_CHAR}*?[A-Za-z0-9]){_PLAIN_CHAR}{{3,}}"
SECRET_RE = re.compile(
    rf"(?P<key>{_SECRET_ASSIGNMENT})"
    rf"(?:(?P<quoted>{_QUOTED_SECRET_VAL})|(?P<plain>{_UNQUOTED_SECRET_VAL}))",
    re.I,
)
BEARER_RE = re.compile(r"(Bearer\s+)([A-Za-z0-9\-._~+/=]{4,})", re.I)
SSH_KEY_RE = re.compile(r"(ssh-(?:rsa|ed25519|ecdsa)\s+)([A-Za-z0-9+/=]{20,})", re.I)
PEM_KEY_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:.*?-----END [A-Z ]*PRIVATE KEY-----)?", re.S)

PLACEHOLDERS = ("<KEY>", "<ID>", "<CARD>", "<PHONE>", "<EMAIL>", "<URL>", "<IP>", "<SECRET>", "<HEX>")


def redact(text: str, counter: collections.Counter | None = None) -> str:
    """Replace secrets / PII with typed placeholders. Order matters (most specific first)."""
    counter = counter if counter is not None else collections.Counter()

    def sub(regex, tag, s, check=None):
        def repl(m):
            if check and not check(m.group(0)):
                return m.group(0)
            counter[tag] += 1
            return tag
        return regex.sub(repl, s)

    def secret(m):
        counter["<SECRET>"] += 1
        val = m.group("quoted")
        if val is not None:
            q = val[0]
            close_q = _QUOTE_CLOSE[q]
            closed = len(val) >= 2 and val.endswith(close_q)
            return m.group("key") + q + "<SECRET>" + (close_q if closed else "")
        return m.group("key") + "<SECRET>"

    def auth_repl(m):
        counter["<SECRET>"] += 1
        return m.group(1) + "<SECRET>"

    text = PEM_KEY_RE.sub(lambda _m: (counter.__setitem__("<SECRET>", counter["<SECRET>"] + 1) or "<SECRET>"), text)
    text = SSH_KEY_RE.sub(auth_repl, text)
    text = BEARER_RE.sub(auth_repl, text)
    text = SECRET_RE.sub(secret, text)
    text = sub(URL_RE, "<URL>", text)
    text = sub(KEY_RE, "<KEY>", text)
    text = sub(EMAIL_RE, "<EMAIL>", text)
    text = sub(IP_RE, "<IP>", text)
    text = sub(ID_RE, "<ID>", text)
    text = sub(CARD_RE, "<CARD>", text,
               check=lambda s: _luhn_ok(re.sub(r"\D", "", s)))
    text = sub(PHONE_RE, "<PHONE>", text)
    return text


def find_leaks(text: str) -> list[str]:
    """Second-pass scan: return kinds of sensitive data still present."""
    leaks = []
    if PEM_KEY_RE.search(text):
        leaks.append("pem_key")
    if any(m.group(2) != "<SECRET>" for m in SSH_KEY_RE.finditer(text)):
        leaks.append("ssh_key")
    if any(m.group(2) != "<SECRET>" for m in BEARER_RE.finditer(text)):
        leaks.append("bearer")
    if KEY_RE.search(text):
        leaks.append("key")
    if EMAIL_RE.search(text):
        leaks.append("email")
    if ID_RE.search(text):
        leaks.append("id")
    for m in CARD_RE.finditer(text):
        if _luhn_ok(re.sub(r"\D", "", m.group(0))):
            leaks.append("card")
            break
    if PHONE_RE.search(text):
        leaks.append("phone")
    if IP_RE.search(text):
        leaks.append("ip")
    for m in SECRET_RE.finditer(text):
        val = m.group("quoted")
        if val is not None:
            inner = val[1:-1] if val.endswith(_QUOTE_CLOSE[val[0]]) else val[1:]
        else:
            inner = m.group("plain")
        if inner != "<SECRET>":
            leaks.append("secret")
            break
    return leaks
