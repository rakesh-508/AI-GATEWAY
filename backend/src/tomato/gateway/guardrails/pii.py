"""PII redaction: hide personal data before it reaches a provider, and before it's logged.

    "Call 98765 43210 or 81234 56789, mail ravi@gmail.com"
        →  "Call [PHONE_1] or [PHONE_2], mail [EMAIL_1]"

Numbered placeholders: the model can still tell two numbers apart ("call the second one"),
and the SAME value always gets the SAME label within one request: "9876543210" in the user's
message and "+91 98765 43210" in a tool result both become [PHONE_1].

Patterns, in this ORDER (order matters: a longer thing that contains a shorter one goes first):
    EMAIL    name@domain.tld, and the obfuscated form name[at]domain[dot]com
    GSTIN    15 chars, e.g. 29ABCPK1234L1Z5. It CONTAINS a PAN, so it is redacted whole
    AADHAAR  12 digits, first digit 2–9, optional 4-4-4 spaces/dashes, and a valid Verhoeff checksum
    PAN      5 letters + 4 digits + 1 letter, the 4th letter is the holder type (P = person, C = company …)
    PHONE    Indian mobile: optional +91 / 91 / 0, then 10 digits starting 6–9, optional space/dash after 5

Digits may be ASCII (9876543210) or Devanagari (९८७६५४३२१०).

Trade-offs:
  - The Aadhaar checksum stops us hiding random 12-digit ids (tracking numbers) — 9 in 10 random
    numbers fail it. A real Aadhaar always passes, so nothing real leaks.
  - Emails written in words ("ravi dot kumar at gmail dot com") are caught ONLY for known mail
    providers (gmail, yahoo, outlook …): a general pattern also matches normal English
    ("look at this dot com site"). "ravi at mycompany dot com" is missed — an NER detector
    (e.g. Presidio) in the trace worker, off the hot path, is the upgrade.
  - Toll-free numbers (1800-…), order ids, PIN codes, IFSC codes and number plates are left alone.

Pattern: each PiiPattern is a small, separate rule. Adding a type = one more entry (O in SOLID).
"""

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

# --- Verhoeff checksum (used by Aadhaar) ---------------------------------------------------------
_D = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5], [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
      [3, 4, 0, 1, 2, 8, 9, 5, 6, 7], [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
      [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3], [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
      [9, 8, 7, 6, 5, 4, 3, 2, 1, 0]]
_P = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4], [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
      [8, 9, 1, 6, 0, 4, 3, 5, 2, 7], [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
      [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8]]


def _digits(text: str) -> str:
    """Only the digits, as ASCII: '+91 ९८७६५-४३२१०' → '919876543210'."""
    return "".join(str(int(ch)) for ch in text if ch.isdecimal())


def verhoeff_ok(number: str) -> bool:
    check = 0
    for i, digit in enumerate(reversed(_digits(number))):
        check = _D[check][_P[i % 8][int(digit)]]
    return check == 0


# --- What "the same value" means, per type --------------------------------------------------------
def _same_email(text: str) -> str:
    text = text.lower()
    text = re.sub(r"\s*[\[(]\s*at\s*[\])]\s*", "@", text)
    text = re.sub(r"\s*[\[(]\s*dot\s*[\])]\s*", ".", text)
    text = re.sub(r"\s+at\s+", "@", text)
    return re.sub(r"\s+dot\s+", ".", text)


def _same_code(text: str) -> str:
    return re.sub(r"[\s-]", "", text).upper()


def _same_phone(text: str) -> str:
    return _digits(text)[-10:]  # +91 98765 43210, 09876543210 and 9876543210 are one number


@dataclass(frozen=True)
class PiiPattern:
    name: str
    regex: re.Pattern[str]
    normalize: Callable[[str], str] = _same_code
    validate: Callable[[str], bool] | None = None  # None = every match counts


D = r"\d"                 # any decimal digit, ASCII or Devanagari (Python's \d is Unicode)
D2_9 = r"[2-9२-९]"
D6_9 = r"[6-9६-९]"
_ALONE_BEFORE, _ALONE_AFTER = r"(?<![\w])", r"(?![\w])"  # not glued to other letters/digits

PII_PATTERNS: list[PiiPattern] = [
    PiiPattern("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), _same_email),
    PiiPattern("email", re.compile(
        r"[A-Za-z0-9._%+-]+\s*[\[(]\s*at\s*[\])]\s*[A-Za-z0-9-]+(?:\s*[\[(]\s*dot\s*[\])]\s*[A-Za-z]{2,})+",
        re.IGNORECASE), _same_email),
    # Written in words: "ravi dot kumar at gmail dot com". Only KNOWN mail providers after "at",
    # or normal English ("look at this dot com site") would match too.
    PiiPattern("email", re.compile(
        _ALONE_BEFORE + r"[A-Za-z0-9_+-]+(?:\s+dot\s+[A-Za-z0-9_+-]+)*\s+at\s+"
        r"(?:gmail|googlemail|yahoo|ymail|outlook|hotmail|live|rediffmail|icloud|protonmail|proton|zoho)"
        r"(?:\s+dot\s+(?:com|in|co|net|org|me))+" + _ALONE_AFTER,
        re.IGNORECASE), _same_email),
    PiiPattern("gstin", re.compile(
        _ALONE_BEFORE + r"\d{2}[A-Za-z]{5}\d{4}[A-Za-z][1-9A-Za-z][Zz][0-9A-Za-z]" + _ALONE_AFTER)),
    PiiPattern("aadhaar", re.compile(
        _ALONE_BEFORE + D2_9 + D + r"{3}[\s-]?" + D + r"{4}[\s-]?" + D + r"{4}" + _ALONE_AFTER),
        validate=verhoeff_ok),
    PiiPattern("pan", re.compile(
        _ALONE_BEFORE + r"[A-Za-z]{3}[ABCFGHJLPTabcfghjlpt][A-Za-z]\d{4}[A-Za-z]" + _ALONE_AFTER)),
    PiiPattern("phone", re.compile(
        r"(?<![\w+])(?:\+?91[\s-]?|0)?" + D6_9 + D + r"{4}[\s-]?" + D + r"{5}" + _ALONE_AFTER),
        _same_phone),
]


@dataclass
class _Redaction:
    """One request's redaction: remembers which value got which label, and counts."""
    labels: dict[tuple[str, str], str] = field(default_factory=dict)
    per_type: Counter = field(default_factory=Counter)  # how many DIFFERENT values per type
    found: Counter = field(default_factory=Counter)     # how many places were redacted

    def label_for(self, pattern: PiiPattern, value: str) -> str:
        key = (pattern.name, pattern.normalize(value))
        if key not in self.labels:
            self.per_type[pattern.name] += 1
            self.labels[key] = f"[{pattern.name.upper()}_{self.per_type[pattern.name]}]"
        self.found[pattern.name] += 1
        return self.labels[key]


class PiiRedactor:
    def __init__(self, patterns: list[PiiPattern] | None = None):
        self._patterns = patterns or PII_PATTERNS

    def redact_text(self, text: str) -> tuple[str, Counter]:
        run = _Redaction()
        return self._redact(text, run), run.found

    def _redact(self, text: str, run: _Redaction) -> str:
        for pattern in self._patterns:
            def replace(match: re.Match[str], pattern: PiiPattern = pattern) -> str:
                value = match.group(0)
                if pattern.validate and not pattern.validate(value):
                    return value  # looks like PII but isn't (e.g. bad Aadhaar checksum): keep it
                return run.label_for(pattern, value)
            text = pattern.regex.sub(replace, text)
        return text

    def redact_messages(self, messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], Counter]:
        """Redact every place a message can hold text, in every role (system, user, assistant, tool):
        content (a string, or a list of parts) and tool-call arguments.
        One label map for the whole request, so a value keeps its label across messages.
        Returns new messages; the originals are not changed."""
        run = _Redaction()
        cleaned = []
        for message in messages:
            message = dict(message)
            content = message.get("content")
            if isinstance(content, str):
                message["content"] = self._redact(content, run)
            elif isinstance(content, list):  # [{"type": "text", "text": "..."}, {"type": "image_url", ...}]
                message["content"] = [
                    {**part, "text": self._redact(part["text"], run)}
                    if isinstance(part, dict) and isinstance(part.get("text"), str) else part
                    for part in content
                ]
            if message.get("tool_calls"):
                calls = []
                for call in message["tool_calls"]:
                    call = {**call, "function": {**call.get("function", {})}}
                    args = call["function"].get("arguments")
                    if isinstance(args, str):
                        call["function"]["arguments"] = self._redact(args, run)
                    calls.append(call)
                message["tool_calls"] = calls
            cleaned.append(message)
        return cleaned, run.found
