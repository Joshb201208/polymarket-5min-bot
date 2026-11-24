"""One explicit text-only OpenAI route for the options desk, no fallbacks."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from datetime import UTC, datetime

import httpx

from stock_agent.options_funnel import StrategistPacket

_URL = "https://api.openai.com/v1/responses"
_RATES = {"gpt-6-luna": (1, 5), "gpt-6.1-terra": (10, 50)}  # tenths of µUSD per token
_INSTRUCTIONS = (
    "Review only the pre-approved template and verified predicate IDs in the JSON packet. "
    "Nominate only if the provided predicates support the template, otherwise abstain. "
    "Copy candidate_id exactly; for nominate copy template_id and every claim ID, veto none, priority 0..2. "
    "For abstain use null template_id, no claim IDs and priority 0. No other fields. "
    "Do not infer any additional facts or suggest trades, legs, sizes, prices, or actions."
)
_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["candidate_id", "template_id", "verdict", "claim_ids", "veto", "priority"],
    "properties": {
        "candidate_id": {"type": "string"},
        "template_id": {"type": ["string", "null"]},
        "verdict": {"type": "string", "enum": ["nominate", "abstain"]},
        "claim_ids": {"type": "array", "items": {"type": "string"}},
        "veto": {"type": "string", "enum": ["none", "insufficient_evidence", "conflict", "no_fit"]},
        "priority": {"type": "integer", "enum": [0, 1, 2]},
    },
}


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate strategist field")
        result[key] = value
    return result


class OpenAIStrategist:
    """The only supplied route. Disabled unless explicitly constructed enabled."""

    def __init__(self, *, client: httpx.AsyncClient, enabled: bool = False, api_key: str = "",
                 model: str = "gpt-6-luna"):
        self._client = client
        self._configured = enabled is True and bool(api_key) and model in _RATES
        self._key, self._model = api_key, model

    @property
    def max_cost_microusd(self) -> int:
        if not self._configured:
            return 0
        i, o = _RATES[self._model]
        return (6000 * i + 400 * o + 9) // 10

    async def choose(
        self, packet: StrategistPacket, *, max_input_tokens: int, max_output_tokens: int, deadline: datetime,
    ) -> object:
        if not self._configured or (max_input_tokens, max_output_tokens) != (6000, 400):
            return None
        remaining = min(10, (deadline - datetime.now(UTC)).total_seconds())
        if remaining <= 0:
            return None
        body = json.dumps({
            "model": self._model, "instructions": _INSTRUCTIONS, "input": json.dumps(asdict(packet), allow_nan=False),
            "store": False, "truncation": "disabled", "tools": [], "tool_choice": "none",
            "reasoning": {"effort": "low"}, "max_output_tokens": max_output_tokens,
            "text": {"format": {"type": "json_schema", "name": "options_desk_template", "strict": True,
                                "schema": _SCHEMA}},
        }, separators=(",", ":"), allow_nan=False).encode()
        # UTF-8 byte bound (plus framing overhead reserved), no tokenizer dependency.
        if len(body) > max_input_tokens - 2_000:
            return None
        raw = bytearray()
        try:
            async with asyncio.timeout(remaining), self._client.stream(
                "POST", _URL, follow_redirects=False, auth=None, content=body, timeout=remaining,
                headers={"Authorization": f"Bearer {self._key}", "Content-Type": "application/json",
                         "Accept-Encoding": "identity"},
            ) as response:
                if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
                    return None
                if response.is_stream_consumed:
                    if len(response.content) > 32_768:
                        return None
                    raw.extend(response.content)
                else:
                    async for chunk in response.aiter_raw(chunk_size=4096):
                        if len(raw) + len(chunk) > 32_768:
                            return None
                        raw.extend(chunk)
            data = json.loads(raw, object_pairs_hook=_unique)
            usage = data["usage"]
            output = data["output"]
            ins, outs = usage["input_tokens"], usage["output_tokens"]
            if (data["status"] != "completed" or data.get("error") or data.get("incomplete_details")
                    or type(ins) is not int or type(outs) is not int or not 0 <= ins <= max_input_tokens
                    or not 0 <= outs <= max_output_tokens or type(output) is not list
                    or any(row["type"] not in {"reasoning", "message"} for row in output)):
                return None
            messages = [row for row in output if row["type"] == "message"]
            if len(messages) != 1 or messages[0]["role"] != "assistant":
                return None
            (part,) = messages[0]["content"]
            if part["type"] != "output_text" or len(part["text"].encode()) > 4000:
                return None
            return json.loads(part["text"], object_pairs_hook=_unique)
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return None
