import pytest

from tomato.gateway.guardrails.topics import find_blocked_topic

TOPICS = ("crypto", "stock tips", "politics")


def user(text):
    return [{"role": "user", "content": text}]


@pytest.mark.parametrize("text, topic", [
    ("Should I buy crypto?", "crypto"),
    ("CRYPTO now", "crypto"),
    ("Give me cryptos to buy", "crypto"),             # plural
    ("Any stock tips for me?", "stock tips"),
    ("any STOCK   TIPS?", "stock tips"),              # any case, any spacing
    ("stock-tips please", "stock tips"),
    ("Let's talk politics.", "politics"),
])
def test_blocked(text, topic):
    assert find_blocked_topic(user(text), TOPICS) == topic


@pytest.mark.parametrize("text", [
    "I love cryptography",          # whole words only
    "My order came cold, refund please",
    "stock of paneer is low",       # "stock" alone isn't "stock tips"
    "",
])
def test_allowed(text):
    assert find_blocked_topic(user(text), TOPICS) is None


def test_only_user_messages_are_checked():
    messages = [
        {"role": "system", "content": "Never discuss crypto."},                        # developer's own words
        {"role": "user", "content": "Where is my order?"},
        {"role": "tool", "tool_call_id": "1", "content": '{"paid_with": "crypto wallet"}'},  # data, not the user
    ]
    assert find_blocked_topic(messages, TOPICS) is None


def test_text_parts_are_checked():
    messages = [{"role": "user", "content": [{"type": "text", "text": "tell me about crypto"}]}]
    assert find_blocked_topic(messages, TOPICS) == "crypto"


def test_no_topics_means_nothing_blocked():
    assert find_blocked_topic(user("crypto politics"), ()) is None


# ---------------------------------------------------------------- Through the gateway
def _team_key(client, topics):
    return client.post("/api/eval/team", json={"blocked_topics": topics}).json()["api_key"]


def _post(client, key, text, stream=False):
    return client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                       json={"model": "auto", "stream": stream, "messages": user(text)})


def test_blocked_request_gets_400_and_no_provider_is_called(client, fake_providers):
    key = _team_key(client, ["crypto"])

    response = _post(client, key, "Which crypto should I buy?")

    assert response.status_code == 400
    assert response.json()["error"] == {
        "message": "This request is about a topic your team has blocked: 'crypto'.",
        "type": "invalid_request_error",
        "code": "blocked_topic",
    }
    assert all(not p.calls for p in fake_providers.values())


def test_blocked_stream_request_also_gets_400(client, fake_providers):
    key = _team_key(client, ["crypto"])

    response = _post(client, key, "crypto?", stream=True)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "blocked_topic"


def test_other_teams_are_not_affected(client):
    _team_key(client, ["crypto"])
    other = _team_key(client, [])

    assert _post(client, other, "Which crypto should I buy?").status_code == 200


def test_topic_check_sees_words_before_pii_redaction(client):
    key = _team_key(client, ["phone number"])

    assert _post(client, key, "change my phone number to 9876543210").status_code == 400


# ---------------------------------------------------------------- Hindi topics (bonus)
HINDI = ("क्रिप्टो", "सट्टा", "दो")


@pytest.mark.parametrize("text, topic", [
    ("क्या मुझे क्रिप्टो खरीदना चाहिए?", "क्रिप्टो"),
    ("आज सट्टा लगाओ", "सट्टा"),
    ("मुझे दो", "दो"),
])
def test_hindi_topic_blocked(text, topic):
    assert find_blocked_topic(user(text), HINDI) == topic


@pytest.mark.parametrize("text", [
    "दोस्त ने बताया",   # "दो" at the start of a longer word
    "बादो",             # "दो" after a vowel sign (ा): Python's \w alone misses it
    "यह सट्टेबाज़ी है",  # a different word that begins like "सट्टा"
])
def test_hindi_topic_whole_words_only(text):
    assert find_blocked_topic(user(text), HINDI) is None
