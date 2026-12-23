"""The chaos header, required by the brief for the graders' automated tests:

    X-Tomato-Chaos: fail-provider=<name>

makes the gateway treat that provider as failing FOR THIS REQUEST ONLY. The request must still
succeed, by falling back to another provider.

We also accept a comma list (fail-provider=groq,gemini) and several directives separated by ";".
Unknown names are ignored. Valid names come from GET /api/eval/providers.

Chaos failures are NOT reported to the circuit breaker: they're fake, and must not block a healthy
provider for everyone else.
"""


def parse_failing_providers(header_value: str | None) -> frozenset[str]:
    if not header_value:
        return frozenset()
    failing: set[str] = set()
    for directive in header_value.split(";"):
        key, _, value = directive.strip().partition("=")
        if key.strip().lower() == "fail-provider":
            failing.update(name.strip().lower() for name in value.split(",") if name.strip())
    return frozenset(failing)
