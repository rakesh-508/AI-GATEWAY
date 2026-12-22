"""Creating and checking API keys.

A key looks like:  tmt_3fJ9...  (the "tmt_" prefix makes leaked keys easy to spot and search for).

We store only a SHA-256 hash of each key. If the database leaks, the attacker gets hashes,
not keys that work. To check a key, we hash what the caller sent and look up that hash.

Why SHA-256 and not bcrypt (which is used for passwords)?
Passwords are short and guessable, so they need a deliberately slow hash. Our keys are
32 random bytes (256 bits), so guessing is impossible either way. A fast hash keeps
the hot path fast, and it lets us find the key with a direct index lookup.
"""

import hashlib
import secrets

KEY_PREFIX = "tmt_"


def generate_api_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_api_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def display_prefix(api_key: str) -> str:
    """The part of the key that is safe to show, for example in the admin UI: 'tmt_3fJ9ab'."""
    return api_key[:10]
