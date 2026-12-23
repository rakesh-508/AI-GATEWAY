import json

import pytest

from tomato.gateway.guardrails.schema import OutputSpec

REFUND_SCHEMA = {
    "type": "object",
    "properties": {"approve": {"type": "boolean"}, "amount_inr": {"type": "number"}},
    "required": ["approve", "amount_inr"],
    "additionalProperties": False,
}
JSON_SCHEMA_FORMAT = {"type": "json_schema", "json_schema": {"name": "refund", "schema": REFUND_SCHEMA}}
GOOD = '{"approve": true, "amount_inr": 450}'


# ---------------------------------------------------------------- the checker
def test_no_response_format_means_nothing_to_check():
    assert OutputSpec.from_request(None) is None
    assert OutputSpec.from_request({"type": "text"}) is None


@pytest.mark.parametrize("text, words", [
    (GOOD, None),
    ('Sure! {"approve": true, "amount_inr": 450}', "not valid JSON"),
    ('{"approve": "yes", "amount_inr": 450}', "at 'approve'"),
    ('{"approve": true}', "'amount_inr' is a required property"),
    ('{"approve": true, "amount_inr": 450, "note": "x"}', "Additional properties"),
    ("", "empty"),
])
def test_schema_problems_are_explained(text, words):
    problem = OutputSpec.from_request(JSON_SCHEMA_FORMAT).problem(text)
    if words is None:
        assert problem is None
    else:
        assert words in problem


def test_json_object_mode_accepts_any_object_only():
    spec = OutputSpec.from_request({"type": "json_object"})
    assert spec.problem('{"a": 1}') is None
    assert spec.problem("[1, 2]") == "The reply must be a JSON object."


def test_a_broken_app_schema_does_not_block_the_answer():
    spec = OutputSpec(schema={"type": "not-a-real-type"})
    assert spec.problem('{"a": 1}') is None


# ---------------------------------------------------------------- through the gateway
def _ask(client, api_key, response_format=JSON_SCHEMA_FORMAT, stream=False):
    return client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {api_key}"}, json={
        "model": "groq/gpt-oss-20b", "stream": stream, "response_format": response_format,
        "messages": [{"role": "user", "content": "Order 1042 came cold. Refund?"}]})


def test_valid_answer_passes_with_one_call(client, api_key, fake_providers):
    fake_providers["groq"].replies = [GOOD]

    response = _ask(client, api_key)

    assert response.status_code == 200
    assert response.headers["X-Tomato-Schema"] == "valid"
    assert len(fake_providers["groq"].calls) == 1


def test_bad_answer_is_repaired_once(client, api_key, fake_providers):
    fake_providers["groq"].replies = ['Sure! Here it is: {"approve": "yes"}', GOOD]

    response = _ask(client, api_key)

    assert response.status_code == 200
    assert response.headers["X-Tomato-Schema"] == "repaired"
    assert json.loads(response.json()["choices"][0]["message"]["content"]) == {"approve": True, "amount_inr": 450}
    repair = fake_providers["groq"].calls[1][0]["messages"]
    assert repair[-2] == {"role": "assistant", "content": 'Sure! Here it is: {"approve": "yes"}'}
    assert "not valid JSON" in repair[-1]["content"]
    assert len(fake_providers["groq"].calls) == 2


def test_both_tries_are_charged(client, api_key, fake_providers):
    single = _ask(client, api_key, response_format=None)  # fake reply "fake answer", one call
    fake_providers["groq"].replies = ["oops", GOOD]

    repaired = _ask(client, api_key)

    assert float(repaired.headers["X-Tomato-Cost-Inr"]) == pytest.approx(2 * float(single.headers["X-Tomato-Cost-Inr"]))


def test_still_bad_after_repair_is_502_never_bad_json(client, api_key, fake_providers):
    fake_providers["groq"].replies = ["oops", "still oops"]

    response = _ask(client, api_key)

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "schema_validation_failed"
    assert len(fake_providers["groq"].calls) == 2  # exactly ONE repair try


def test_no_header_without_response_format(client, api_key):
    assert "X-Tomato-Schema" not in _ask(client, api_key, response_format=None).headers


def test_streams_are_passed_through_unchecked(client, api_key, fake_providers):
    response = _ask(client, api_key, stream=True)

    assert response.status_code == 200
    assert "X-Tomato-Schema" not in response.headers
