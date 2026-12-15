"""Refuse memories that look like credentials (ADR-065 §5): a memory is replayed into every later prompt.

Only real credential shapes match (provider key prefixes, tokens, private keys, `password=` with a value), so a
sentence like "the password reset flow uses email" is still a memory.
"""

import re

# Not preceded by a token character, so `sk-` inside "risk-based" is no key.
_START = r"(?<![A-Za-z0-9_-])"

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("an API key", re.compile(_START + r"sk-(?:or-|ant-|proj-)?(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{20,}")),
    ("a Stripe key", re.compile(_START + r"[sr]k_(?:live|test)_[A-Za-z0-9]{16,}")),
    ("an AWS key", re.compile(_START + r"(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])")),
    ("a GitHub token", re.compile(_START + r"(?:gh[opusr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})")),
    ("a Slack token", re.compile(_START + r"xox[abpsr]-[A-Za-z0-9-]{10,}")),
    ("a Google key", re.compile(_START + r"AIza[0-9A-Za-z_-]{35}")),
    ("a Tavily key", re.compile(_START + r"tvly-[A-Za-z0-9_-]{16,}")),
    ("a bearer token", re.compile(r"\bbearer\s+(?=[A-Za-z0-9._~+/=-]*\d)[A-Za-z0-9._~+/=-]{20,}", re.IGNORECASE)),
    ("a JWT", re.compile(_START + r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("a private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    (
        "a password or secret",
        re.compile(
            r"\b(?:password|passwd|pwd|token|secret|api[_-]?key|access[_-]?key|client[_-]?secret)\s*[=:]\s*"
            r"[\"']?[^\s\"']{6,}",
            re.IGNORECASE,
        ),
    ),
)


def secret_in(text: str) -> str | None:
    """What kind of secret `text` seems to hold ("an API key"), or None when it holds none."""
    # TS: `next(<generator>, None)` is `.find(...) ?? null` over the patterns.
    return next((kind for kind, pattern in _PATTERNS if pattern.search(text)), None)
