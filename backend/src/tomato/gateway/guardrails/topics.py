"""Blocked topics: a team lists subjects its app must never discuss; we refuse those requests.

    team.blocked_topics = ["crypto", "stock tips"]
    "Should I buy crypto?"        → blocked ("crypto")
    "Any STOCK   TIPS for me?"    → blocked ("stock tips": any case, any spacing)
    "Give me cryptos to buy"      → blocked (simple plural: s / es)
    "I love cryptography"         → allowed (whole words only)

How: each topic becomes a whole-word, case-insensitive pattern. Only what the END USER wrote is
checked (role "user"). Not the system prompt (the team's own developer wrote it) and not tool
results (an orders DB row saying "paid via crypto wallet" must not block a refund).

Trade-off: keywords miss paraphrases ("digital coins", "bitcoin" for "crypto"). The upgrade is an
embedding classifier (we add embeddings in Step 10 for the cache): compare the message to each
topic's meaning, block above a similarity threshold. Teams can also list synonyms today.
"""

import re
from functools import lru_cache
from typing import Any


# A letter, in any script. Python's \w misses Hindi vowel signs (ा ो ौ ं), so "दो" would match
# inside "बादो"; adding the Devanagari block keeps whole-word matching right in Hindi too.
_LETTER = r"[\w\u0900-\u097F]"


@lru_cache(maxsize=1024)
def _pattern(topic: str) -> re.Pattern[str]:
    words = [re.escape(w) for w in topic.split()]
    # words joined by any whitespace/hyphen; the last word may take a plural s/es
    return re.compile(f"(?<!{_LETTER})" + r"[\s-]+".join(words) + f"(?:e?s)?(?!{_LETTER})",
                      re.IGNORECASE)


def user_text(messages: list[dict[str, Any]]) -> str:
    """Everything the end user typed: string content and text parts of role 'user' messages."""
    texts = []
    for message in messages:
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts += [p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str)]
    return "\n".join(texts)


def find_blocked_topic(messages: list[dict[str, Any]], topics: tuple[str, ...]) -> str | None:
    """The first blocked topic the user's messages mention, or None."""
    text = user_text(messages)
    for topic in topics:
        if topic.strip() and _pattern(topic.strip()).search(text):
            return topic
    return None
