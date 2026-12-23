"""Prompt templates: messages with {{variables}}.

    [{"role": "system", "content": "You are Tomato support. Refund limit: ₹{{limit}}."},
     {"role": "user",   "content": "Order {{order_id}}: {{complaint}}"}]
    + {"limit": 500, "order_id": "1042", "complaint": "food arrived cold"}
    → [{"role": "system", "content": "You are Tomato support. Refund limit: ₹500."},
       {"role": "user",   "content": "Order 1042: food arrived cold"}]

Why plain {{name}} replacement and not Jinja: a template is DATA edited in the admin UI.
A real template engine can run loops and code; plain replacement can't, so a prompt edit
can never execute anything. Values are inserted once, so a value containing "{{x}}" stays as text.
"""

import json
import re
from typing import Any

VARIABLE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
ROLES = {"system", "developer", "user", "assistant"}


class TemplateError(ValueError):
    pass


def validate_messages(messages: Any) -> list[dict[str, str]]:
    if not isinstance(messages, list) or not messages:
        raise TemplateError("A prompt needs at least one message.")
    for i, message in enumerate(messages):
        if not isinstance(message, dict) or message.get("role") not in ROLES:
            raise TemplateError(f"Message {i}: role must be one of {sorted(ROLES)}.")
        if not isinstance(message.get("content"), str) or not message["content"].strip():
            raise TemplateError(f"Message {i}: content must be non-empty text.")
    return [{"role": m["role"], "content": m["content"]} for m in messages]


def variables_in(messages: list[dict[str, str]]) -> list[str]:
    """Variable names in order of first appearance, each once."""
    seen: dict[str, None] = {}
    for message in messages:
        for name in VARIABLE.findall(message["content"]):
            seen.setdefault(name)
    return list(seen)


def _as_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def render(messages: list[dict[str, str]], values: dict[str, Any]) -> list[dict[str, str]]:
    missing = [name for name in variables_in(messages) if name not in values]
    if missing:
        raise TemplateError(f"Missing prompt variables: {', '.join(missing)}.")
    return [{"role": m["role"], "content": VARIABLE.sub(lambda match: _as_text(values[match.group(1)]), m["content"])}
            for m in messages]
