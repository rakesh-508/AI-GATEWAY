def ask(client, key):
    return client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                       json={"model": "groq/gpt-oss-20b", "messages": [{"role": "user", "content": "hi"}]})


def new_key(client, rpm):
    return client.post("/api/eval/team", json={"rpm": rpm}).json()["api_key"]


def test_requests_over_the_limit_get_a_clear_429(client, fake_providers):
    key = new_key(client, rpm=2)

    assert ask(client, key).status_code == 200
    assert ask(client, key).status_code == 200
    third = ask(client, key)

    assert third.status_code == 429
    assert third.json()["error"]["code"] == "rate_limit_exceeded"
    assert "2 requests per minute" in third.json()["error"]["message"]
    assert 1 <= int(third.headers["Retry-After"]) <= 60
    assert third.headers["X-RateLimit-Limit"] == "2"


def test_rejected_request_never_reaches_the_provider(client, fake_providers):
    key = new_key(client, rpm=1)
    ask(client, key)
    calls = len(fake_providers["groq"].calls)

    ask(client, key)

    assert len(fake_providers["groq"].calls) == calls


def test_limit_is_per_key(client):
    a, b = new_key(client, rpm=1), new_key(client, rpm=1)

    assert ask(client, a).status_code == 200
    assert ask(client, a).status_code == 429
    assert ask(client, b).status_code == 200  # b has its own window


def test_streams_are_rate_limited_too(client):
    key = new_key(client, rpm=1)
    body = {"model": "groq/gpt-oss-20b", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
    headers = {"Authorization": f"Bearer {key}"}

    assert client.post("/v1/chat/completions", headers=headers, json=body).status_code == 200
    assert client.post("/v1/chat/completions", headers=headers, json=body).status_code == 429
