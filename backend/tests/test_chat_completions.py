from tomato.gateway.providers.base import ProviderError

HELLO = {"messages": [{"role": "user", "content": "hi"}]}


def auth(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def test_chat_goes_to_the_right_provider(client, api_key, fake_providers):
    response = client.post("/v1/chat/completions", headers=auth(api_key), json={"model": "gemini/flash-lite", **HELLO})

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "hello from fake gemini"
    # the adapter received the provider's REAL model name, not ours
    assert fake_providers["gemini"].calls[0][1] == "gemini-3.5-flash-lite"
    assert fake_providers["groq"].calls == []


def test_response_uses_our_model_name_and_debug_headers(client, api_key):
    response = client.post("/v1/chat/completions", headers=auth(api_key), json={"model": "groq/gpt-oss-20b", **HELLO})

    assert response.json()["model"] == "groq/gpt-oss-20b"
    assert response.json()["usage"]["total_tokens"] == 15
    assert response.headers["X-Tomato-Provider"] == "groq"
    assert response.headers["X-Tomato-Model"] == "groq/gpt-oss-20b"


def test_unknown_model_still_gets_an_answer(client, api_key):
    response = client.post("/v1/chat/completions", headers=auth(api_key), json={"model": "auto", **HELLO})

    assert response.status_code == 200
    assert response.headers["X-Tomato-Model"] == "groq/gpt-oss-20b"  # Step 5 will route by policy instead


def test_extra_openai_fields_are_passed_through(client, api_key, fake_providers):
    body = {"model": "groq/gpt-oss-20b", **HELLO, "temperature": 0.2, "tools": [{"type": "function", "function": {"name": "f"}}]}

    client.post("/v1/chat/completions", headers=auth(api_key), json=body)

    payload = fake_providers["groq"].calls[0][0]
    assert payload["temperature"] == 0.2
    assert payload["tools"][0]["function"]["name"] == "f"
    assert "model" not in payload  # the adapter adds the provider's own model name


def test_chat_requires_an_api_key(client):
    response = client.post("/v1/chat/completions", json={"model": "auto", **HELLO})

    assert response.status_code == 401


def test_empty_messages_are_rejected(client, api_key):
    response = client.post("/v1/chat/completions", headers=auth(api_key), json={"model": "auto", "messages": []})

    assert response.status_code == 422


def test_all_providers_down_gives_502(client, api_key, fake_providers):
    for fake in fake_providers.values():
        fake.fail_with = ProviderError(fake.name, "boom", status_code=503, retryable=True, kind="server_error")

    response = client.post("/v1/chat/completions", headers=auth(api_key), json={"model": "groq/gpt-oss-20b", **HELLO})

    assert response.status_code == 502
    assert response.json()["error"]["type"] == "upstream_error"


def test_every_provider_rejecting_our_request_gives_400(client, api_key, fake_providers):
    for fake in fake_providers.values():
        fake.fail_with = ProviderError(fake.name, "bad field", status_code=400, retryable=False, kind="bad_request")

    response = client.post("/v1/chat/completions", headers=auth(api_key), json={"model": "groq/gpt-oss-20b", **HELLO})

    assert response.status_code == 400
    assert "bad field" in response.json()["error"]["message"]


def test_models_list_shows_the_menu(client, api_key):
    ids = [m["id"] for m in client.get("/v1/models", headers=auth(api_key)).json()["data"]]

    assert "groq/gpt-oss-20b" in ids and "gemini/flash" in ids


def test_tool_call_conversation_is_passed_through_unchanged(client, api_key, fake_providers):
    """Turn 2 of a tool call: the assistant's tool_calls and our tool result must reach the provider as-is."""
    messages = [
        {"role": "user", "content": "Status of order 123?"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "get_order", "arguments": '{"order_id":"123"}'}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": '{"status":"delivered"}'},
    ]

    client.post("/v1/chat/completions", headers=auth(api_key), json={"model": "groq/gpt-oss-20b", "messages": messages})

    sent = fake_providers["groq"].calls[0][0]["messages"]
    assert sent[1]["tool_calls"][0]["function"]["name"] == "get_order"
    assert sent[2] == {"role": "tool", "tool_call_id": "call_1", "content": '{"status":"delivered"}'}
