"""JSON output validation: when an app asks for JSON, make sure it really gets JSON.

The app says what it wants with OpenAI's response_format:
    {"type": "json_object"}                                  → any valid JSON object
    {"type": "json_schema", "json_schema": {"schema": {...}}} → JSON that matches this JSON Schema

Models sometimes break the format: text around the JSON, a missing field, "5" instead of 5.
The app's code then crashes on json.loads. So the gateway checks the answer, and if it's wrong,
gives the model ONE repair try: we send back its own answer plus the exact error, and ask for a fix.

    answer ok          → return it             (X-Tomato-Schema: valid)
    bad → repair ok    → return the repair     (X-Tomato-Schema: repaired)
    bad → repair bad   → 502 schema_validation_failed (never hand bad JSON to the app)

Why only one retry: each try costs tokens and seconds; if a model fails twice, a third try
rarely helps. Both tries are charged to the team's budget.

Streams are not checked: the chunks are already sent before we could see the whole answer.
"""

import json
from dataclasses import dataclass
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, UnknownType


@dataclass(frozen=True)
class OutputSpec:
    schema: dict[str, Any] | None  # None = any JSON object (json_object mode)

    @classmethod
    def from_request(cls, response_format: Any) -> "OutputSpec | None":
        if not isinstance(response_format, dict):
            return None
        if response_format.get("type") == "json_object":
            return cls(schema=None)
        if response_format.get("type") == "json_schema":
            schema = (response_format.get("json_schema") or {}).get("schema")
            return cls(schema=schema if isinstance(schema, dict) else None)
        return None  # "text" or unknown: nothing to check

    def problem(self, text: str | None) -> str | None:
        """What's wrong with this answer, in words the model can act on. None = it's fine."""
        if not text or not text.strip():
            return "The reply was empty."
        try:
            value = json.loads(text)
        except json.JSONDecodeError as e:
            return f"The reply is not valid JSON ({e.msg} at character {e.pos}). Reply with JSON only, no other text."
        if self.schema is None:
            return None if isinstance(value, dict) else "The reply must be a JSON object."
        try:
            Draft202012Validator.check_schema(self.schema)
            errors = sorted(Draft202012Validator(self.schema).iter_errors(value), key=lambda e: list(e.path))
        except (SchemaError, UnknownType):
            return None  # the APP's schema is broken: not the model's fault, don't block on it
        if not errors:
            return None
        return "The JSON does not match the schema: " + "; ".join(
            f"at '{'/'.join(map(str, e.path)) or '(root)'}': {e.message}" for e in errors[:5])


def answer_text(body: dict) -> str | None:
    """The assistant's text in an OpenAI response body."""
    try:
        return body["choices"][0]["message"].get("content")
    except (KeyError, IndexError, TypeError, AttributeError):
        return None


def repair_messages(messages: list[dict], bad_answer: str | None, problem: str) -> list[dict]:
    """The conversation for the repair try: the original + the model's bad answer + what to fix."""
    return [
        *messages,
        {"role": "assistant", "content": bad_answer or ""},
        {"role": "user", "content": f"{problem}\nReturn ONLY the corrected JSON, nothing else."},
    ]
