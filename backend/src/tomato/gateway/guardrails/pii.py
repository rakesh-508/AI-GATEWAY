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

Hindi and spoken forms (people dictate numbers, and voice-to-text writes them as words):
    SPOKEN   phone / Aadhaar digits said one by one, in Hindi, Hinglish or English, mixed freely:
             "नौ आठ सात छह पांच चार तीन दो एक शून्य", "nau aath saat chhe ...", "98765 four three two one zero",
             with "double"/"triple" (डबल नौ = 99). Same number as the digit form → same label.
    EMAIL    Hindi and Indian-English joining words: "ravi एट gmail डॉट com", "ravi at the rate gmail dot com".

Trade-offs:
  - The Aadhaar checksum stops us hiding random 12-digit ids (tracking numbers) — 9 in 10 random
    numbers fail it. A real Aadhaar always passes, so nothing real leaks.
  - Emails written in words ("ravi dot kumar at gmail dot com") are caught ONLY for known mail
    providers (gmail, yahoo, outlook …): a general pattern also matches normal English
    ("look at this dot com site"). "ravi at mycompany dot com" is missed — an NER detector
    (e.g. Presidio) in the trace worker, off the hot path, is the upgrade.
  - Toll-free numbers (1800-…), order ids, PIN codes, IFSC codes and number plates are left alone.
  - Spoken numbers are caught only digit by digit ("nau aath ..."). Hindi two-digit names
    ("अट्ठानवे" = 98, "ninety eight") are not parsed: Hindi has a separate word for each of 0–99.
  - A run of number words is redacted only when 10–12 of its digits form a valid mobile or a
    checksum-valid Aadhaar, so "do" (two) or "sat" (seven) in normal text are never touched.

Pattern: each rule (PiiPattern, SpokenNumbers) is a small, separate strategy with one method,
apply(text, run). Adding a type = one more entry in PII_RULES (O in SOLID).
"""

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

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
    text = re.sub(r"\s+(?:at\s+the\s+rate(?:\s+of)?|एट|ऐट)\s+", "@", text)
    text = re.sub(r"\s+(?:डॉट|डोट)\s+", ".", text)
    text = text.replace("जीमेल", "gmail").replace("कॉम", "com")
    text = re.sub(r"\s*[\[(]\s*at\s*[\])]\s*", "@", text)
    text = re.sub(r"\s*[\[(]\s*dot\s*[\])]\s*", ".", text)
    text = re.sub(r"\s+at\s+", "@", text)
    return re.sub(r"\s+dot\s+", ".", text)


def _same_code(text: str) -> str:
    return re.sub(r"[\s-]", "", text).upper()


def _same_phone(text: str) -> str:
    return _digits(text)[-10:]  # +91 98765 43210, 09876543210 and 9876543210 are one number


class PiiRule(Protocol):
    """One kind of PII finder. apply() returns the text with every value it finds replaced by a label."""
    def apply(self, text: str, run: "_Redaction") -> str: ...


@dataclass(frozen=True)
class PiiPattern:
    """A rule that is one regex: every match (that passes validate) is one value."""
    name: str
    regex: re.Pattern[str]
    normalize: Callable[[str], str] = _same_code
    validate: Callable[[str], bool] | None = None  # None = every match counts

    def apply(self, text: str, run: "_Redaction") -> str:
        def replace(match: re.Match[str]) -> str:
            value = match.group(0)
            if self.validate and not self.validate(value):
                return value  # looks like PII but isn't (e.g. bad Aadhaar checksum): keep it
            return run.label_for(self.name, self.normalize(value))
        return self.regex.sub(replace, text)


D = r"\d"                 # any decimal digit, ASCII or Devanagari (Python's \d is Unicode)
D2_9 = r"[2-9२-९]"
D6_9 = r"[6-9६-९]"
# Not glued to other letters/digits. The Devanagari block is added because Python's \w misses
# Hindi vowel signs (ा ो ौ ं): without it a boundary could fall in the middle of a Hindi word.
_ALONE_BEFORE, _ALONE_AFTER = r"(?<![\w\u0900-\u097F])", r"(?![\w\u0900-\u097F])"
_AT = r"(?:at\s+the\s+rate(?:\s+of)?|at|एट|ऐट)"
_DOT = r"(?:dot|डॉट|डोट)"

PII_RULES: list[PiiRule] = [
    PiiPattern("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), _same_email),
    PiiPattern("email", re.compile(
        r"[A-Za-z0-9._%+-]+\s*[\[(]\s*at\s*[\])]\s*[A-Za-z0-9-]+(?:\s*[\[(]\s*dot\s*[\])]\s*[A-Za-z]{2,})+",
        re.IGNORECASE), _same_email),
    # Written in words: "ravi dot kumar at gmail dot com". Only KNOWN mail providers after "at",
    # or normal English ("look at this dot com site") would match too.
    # Also in Hindi / Indian English: "ravi एट gmail डॉट com", "ravi at the rate gmail dot com".
    PiiPattern("email", re.compile(
        _ALONE_BEFORE + r"[A-Za-z0-9_+-]+(?:\s+" + _DOT + r"\s+[A-Za-z0-9_+-]+)*\s+" + _AT + r"\s+"
        r"(?:gmail|googlemail|yahoo|ymail|outlook|hotmail|live|rediffmail|icloud|protonmail|proton|zoho|जीमेल)"
        r"(?:\s+" + _DOT + r"\s+(?:com|in|co|net|org|me|कॉम))+" + _ALONE_AFTER,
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


# --- Spoken numbers: digits said one word at a time -----------------------------------------------
_DIGIT_WORDS = {  # Hindi (Devanagari), Hinglish (Roman) and English, with common spellings
    "0": "zero shunya shoonya sunya sifar शून्य जीरो \u095bीरो \u091c\u093cीरो",
    "1": "one ek aik एक",
    "2": "two do doh दो",
    "3": "three teen tin तीन",
    "4": "four char chaar चार",
    "5": "five paanch panch paach पांच पाँच",
    "6": "six chhe chhah chah chhai chhey cheh छह छः छे छै",
    "7": "seven saat sat सात",
    "8": "eight aath ath aat आठ",
    "9": "nine nau nao nou नौ",
}
_WORD_TO_DIGIT = {word: digit for digit, words in _DIGIT_WORDS.items() for word in words.split()}
_REPEAT_WORDS = {"double": 2, "dabal": 2, "डबल": 2, "triple": 3, "tripal": 3, "ट्रिपल": 3}


def _alternatives(words) -> str:
    return "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))  # longest first


_WORD = f"(?:{_alternatives(_WORD_TO_DIGIT)})"


def _token(named: bool) -> str:
    """One spoken piece: "nine", "double nine", "डबल 9", or a digit group "98765"."""
    def group(name: str) -> str:  # a named group for reading pieces; a plain one inside _RUN
        return f"(?P<{name}>" if named else "(?:"
    return (_ALONE_BEFORE
            + f"(?:{group('times')}{_alternatives(_REPEAT_WORDS)})[\\s-]+{group('repeated')}{_WORD}|\\d(?!\\d))"
            + f"|{group('word')}{_WORD})|{group('group')}\\d{{1,12}}))"
            + _ALONE_AFTER)


_TOKEN = re.compile(_token(named=True), re.IGNORECASE)
_RUN = re.compile(f"{_token(False)}(?:[\\s,-]+{_token(False)})+", re.IGNORECASE)  # 2+ pieces in a row


@dataclass(frozen=True)
class _Piece:
    start: int
    end: int
    digits: str
    spoken: bool  # False for a plain digit group


def _pieces(run_text: str) -> list[_Piece]:
    pieces = []
    for m in _TOKEN.finditer(run_text):
        if m["group"]:
            pieces.append(_Piece(m.start(), m.end(), _digits(m["group"]), False))
            continue
        word = m["repeated"] or m["word"]
        digit = _WORD_TO_DIGIT.get(word.lower()) or _WORD_TO_DIGIT.get(word) or _digits(word)
        times = _REPEAT_WORDS.get(m["times"].lower()) if m["times"] else 1
        pieces.append(_Piece(m.start(), m.end(), digit * times, True))
    return pieces


def _as_mobile(digits: str) -> str | None:
    """The 10-digit mobile these digits spell, or None. Allows a 0 or 91 in front."""
    for prefix in ("", "0", "91"):
        rest = digits[len(prefix):]
        if digits.startswith(prefix) and len(rest) == 10 and rest[0] in "6789":
            return rest
    return None


def _as_aadhaar(digits: str) -> str | None:
    return digits if len(digits) == 12 and digits[0] in "23456789" and verhoeff_ok(digits) else None


class SpokenNumbers:
    """Finds mobiles and Aadhaar numbers said digit by digit, in any mix of Hindi, Hinglish,
    English and digit groups: "mera number nau aath saat chhe 54321 zero hai".

    A run of number words can be longer than the number ("order ek, phone nine eight ... zero"),
    so inside each run we look for the LONGEST stretch, from the earliest start, that spells a
    valid mobile (10 digits starting 6–9) or a checksum-valid Aadhaar, and that contains at least
    one spoken word (plain digit groups are the digit rules' job). Everything else stays as it was.
    The label key is the digits, so "nau aath ..." and "98..." get the SAME label."""

    def apply(self, text: str, run: "_Redaction") -> str:
        return _RUN.sub(lambda m: self._redact_run(m.group(0), run), text)

    def _redact_run(self, run_text: str, run: "_Redaction") -> str:
        pieces, out, kept_until, i = _pieces(run_text), [], 0, 0
        while i < len(pieces):
            found = None  # (last piece index, type, key)
            digits, spoken = "", False
            for j in range(i, len(pieces)):
                digits += pieces[j].digits
                spoken = spoken or pieces[j].spoken
                if len(digits) > 12:
                    break
                if spoken and (mobile := _as_mobile(digits)):
                    found = (j, "phone", mobile)
                elif spoken and (aadhaar := _as_aadhaar(digits)):
                    found = (j, "aadhaar", aadhaar)
            if found is None:
                i += 1
                continue
            j, name, key = found
            out += [run_text[kept_until:pieces[i].start], run.label_for(name, key)]
            kept_until, i = pieces[j].end, j + 1
        return "".join(out) + run_text[kept_until:]


# Last: by now the digit rules have replaced every plain number with a label.
PII_RULES.append(SpokenNumbers())


@dataclass
class _Redaction:
    """One request's redaction: remembers which value got which label, and counts."""
    labels: dict[tuple[str, str], str] = field(default_factory=dict)
    per_type: Counter = field(default_factory=Counter)  # how many DIFFERENT values per type
    found: Counter = field(default_factory=Counter)     # how many places were redacted

    def label_for(self, name: str, value_key: str) -> str:
        """value_key is the value in its "same value" form (e.g. a phone's last 10 digits)."""
        key = (name, value_key)
        if key not in self.labels:
            self.per_type[name] += 1
            self.labels[key] = f"[{name.upper()}_{self.per_type[name]}]"
        self.found[name] += 1
        return self.labels[key]


class PiiRedactor:
    def __init__(self, rules: list[PiiRule] | None = None):
        self._rules = rules or PII_RULES

    def redact_text(self, text: str) -> tuple[str, Counter]:
        run = _Redaction()
        return self._redact(text, run), run.found

    def _redact(self, text: str, run: _Redaction) -> str:
        for rule in self._rules:
            text = rule.apply(text, run)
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
