"""RefundAgent: the tool-calling loop.

    messages = [system prompt, …earlier turns…, customer message]
    repeat (at most MAX_STEPS times):
        ask the LLM THROUGH THE GATEWAY with the 4 tools        ← one gateway request = one trace
        the model asked for tools? → run each, append the results as role "tool" messages, ask again
        the model answered in text? → that's the reply. Done.

It uses the official OpenAI Python SDK with base_url = our gateway. Nothing in this file knows
about Groq, Gemini, routing, budgets or PII: the gateway handles all of that. That's the proof
that the gateway is OpenAI-compatible: a normal OpenAI client works unchanged.

Every call carries X-Tomato-Session: <session id>, so the dashboard can show all LLM calls of one
conversation together. The model's assistant messages are sent back unchanged (Gemini adds a
"thought signature" to tool calls and refuses the next call without it).
"""

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from typing import Any

from openai import OpenAI

from tomato.agent.tools import TOOLS, OrderStore

MAX_STEPS = 6
POLICY_FIRST = {"ok": False, "error": "Refund refused: read the rules first. Call get_refund_policy, check that the "
                                      "customer's reason for THIS order is valid, then decide again."}

SYSTEM_PROMPT = """You are Tomato's refund assistant, chatting with a customer.
- Always call get_order first, then get_refund_policy, before deciding about a refund.
- The reason must be what the customer said about THIS order. Never guess it, and never reuse a complaint
  about another order from earlier in the chat. If they gave no reason, ask what was wrong.
- Decide with the policy: refund valid complaints with issue_refund, politely refuse invalid ones,
  and use escalate_to_human for amounts above the limit or unclear cases.
- Never say a refund is done unless issue_refund returned ok: true. If it refused, explain why.
- Reply to the customer in 1-3 short, friendly sentences, in plain text."""


@dataclass
class Step:
    tool: str
    arguments: dict[str, Any]
    result: dict[str, Any]


@dataclass
class AgentResult:
    reply: str
    session_id: str
    steps: list[Step] = field(default_factory=list)
    request_ids: list[str] = field(default_factory=list)   # one per gateway call → its trace
    models: list[str] = field(default_factory=list)         # which model answered each call
    history: list[dict[str, Any]] = field(default_factory=list)  # send back next turn (the server keeps no state)


class RefundAgent:
    def __init__(self, llm: OpenAI, store: OrderStore, *, model: str = "auto"):
        self._llm = llm      # an OpenAI client whose base_url is the GATEWAY
        self._store = store
        self._model = model

    async def run(self, message: str, history: list[dict[str, Any]] | None = None,
                  session_id: str | None = None) -> AgentResult:
        session_id = session_id or str(uuid.uuid4())
        turns = [m for m in (history or []) if m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str)]
        messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}, *turns,
                                          {"role": "user", "content": message}]
        result = AgentResult(reply="", session_id=session_id)

        for _ in range(MAX_STEPS):
            assistant = await self._ask(messages, session_id, result)
            messages.append(assistant)
            calls = assistant.get("tool_calls") or []
            if not calls:
                result.reply = (assistant.get("content") or "").strip()
                break
            # Tool results aren't kept between turns, so a model deep in a chat may skip the rules (seen live: it
            # refunded "I changed my mind" as "food arrived cold"). No refund before it has read them THIS turn.
            policy_read = any(s.tool == "get_refund_policy" for s in result.steps)
            for call in calls:
                name = call["function"]["name"]
                try:
                    args = json.loads(call["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    args, output = {}, {"ok": False, "error": "Arguments were not valid JSON."}
                else:
                    if name == "issue_refund" and not policy_read:
                        output = POLICY_FIRST
                    else:
                        output = await self._store.run_tool(name, args, session_id)
                result.steps.append(Step(tool=name, arguments=args, result=output))
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(output)})
        else:  # never stopped calling tools: don't loop forever (cost!), hand over to a person
            result.reply = "Sorry, I couldn't finish this. I've passed your case to a human agent."

        result.history = [*turns, {"role": "user", "content": message}, {"role": "assistant", "content": result.reply}]
        return result

    async def _ask(self, messages: list[dict[str, Any]], session_id: str, result: AgentResult) -> dict[str, Any]:
        # The OpenAI client is synchronous; run it in a thread so the agent's server stays responsive.
        raw = await asyncio.to_thread(
            self._llm.chat.completions.with_raw_response.create,
            model=self._model, messages=messages, tools=TOOLS, tool_choice="auto",
            extra_headers={"X-Tomato-Session": session_id})
        completion = raw.parse()
        result.request_ids.append(raw.headers.get("x-request-id", ""))
        result.models.append(raw.headers.get("x-tomato-model", completion.model))
        # model_dump keeps extra provider fields (e.g. Gemini's thought signature) so we can send them back
        return completion.choices[0].message.model_dump(exclude_none=True)
