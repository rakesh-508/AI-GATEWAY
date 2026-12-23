"""Redis connection. One client (with its own connection pool) per process, created at startup."""

from redis.asyncio import Redis


def create_redis(url: str) -> Redis:
    # decode_responses=True: values come back as str, not bytes.
    # Short timeouts: Redis is on the hot path; if it's slow, fail quickly rather than hang the request.
    return Redis.from_url(url, decode_responses=True, socket_timeout=1.0, socket_connect_timeout=1.0)
