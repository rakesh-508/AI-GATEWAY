"""Scorers: is this answer correct? Each dataset picks one.

    {"type": "exact"}                         whole answer == expected   (ignores case and outer spaces)
    {"type": "contains"}                      expected appears in the answer (ignores case)   ← default
    {"type": "starts_with"}                   answer begins with expected  ("APPROVE …")
    {"type": "json_field", "field": "decision"}  answer is JSON and answer["decision"] == expected

Why simple rules and not "ask an LLM to grade": they're free, instant and give the same score every
time, so v1 vs v2 differences are real, not grader noise. An LLM judge is the upgrade for open-ended
answers ("was this reply polite?") where no rule fits.
Pattern: Strategy — add a scorer = add one function to SCORERS (open/closed).
"""

import json
from collections.abc import Callable
from typing import Any


def _norm(text: str) -> str:
    return " ".join(str(text).split()).lower()


def exact(output: str, expected: str, config: dict) -> bool:
    return _norm(output) == _norm(expected)


def contains(output: str, expected: str, config: dict) -> bool:
    return _norm(expected) in _norm(output)


def starts_with(output: str, expected: str, config: dict) -> bool:
    return _norm(output).startswith(_norm(expected))


def json_field(output: str, expected: str, config: dict) -> bool:
    try:
        value: Any = json.loads(output)
        for part in str(config["field"]).split("."):
            value = value[part]
    except (ValueError, KeyError, TypeError, IndexError):
        return False
    return _norm(json.dumps(value) if not isinstance(value, str) else value) == _norm(expected)


SCORERS: dict[str, Callable[[str, str, dict], bool]] = {
    "exact": exact, "contains": contains, "starts_with": starts_with, "json_field": json_field,
}


def validate_scorer(config: dict) -> dict:
    config = config or {"type": "contains"}
    if config.get("type") not in SCORERS:
        raise ValueError(f"scorer.type must be one of {sorted(SCORERS)}.")
    if config["type"] == "json_field" and not config.get("field"):
        raise ValueError('json_field needs "field", e.g. {"type": "json_field", "field": "decision"}.')
    return config


def score(output: str | None, expected: str, config: dict) -> bool:
    if output is None:
        return False
    return SCORERS[config.get("type", "contains")](output, expected, config)
