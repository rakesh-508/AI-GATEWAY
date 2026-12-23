"""RequestContext: the facts about ONE request that every step can read and add to.

    auth          who is calling (Step 2)
    failing       providers the chaos header says to treat as failing (Step 6)
    pii_redacted  what the PII guardrail hid, e.g. {"phone": 2, "email": 1} (Step 8)

Traces (Step 9) will read this object to record what happened to the request.
"""

from collections import Counter
from dataclasses import dataclass, field

from tomato.gateway.auth import AuthContext


@dataclass
class RequestContext:
    auth: AuthContext
    failing: frozenset[str] = frozenset()
    pii_redacted: Counter = field(default_factory=Counter)
