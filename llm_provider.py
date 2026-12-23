"""One structured-JSON call, whichever provider the model name belongs to.

The pipeline was Gemini-only. `disentangle.py` now also runs on OpenAI and
Anthropic, because
the day-splitting prompt is the one place where instruction following (every
message number exactly once, strict JSON) is the whole job, and it is 3% of the
token volume: The best model we can find is affordable there even when it would
not be for summaries. Everything else still calls Gemini directly.

The model name picks the provider. There is no provider setting to keep in sync
with it, and a run's cache rows and cost report already carry the model name.
"""
from __future__ import annotations

import copy
import json
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager

from config import (
    GENAI_TIMEOUT_SEC, anthropic_api_key, anthropic_workspace_id, api_key,
    openai_api_key,
)
import genai_json
import genai_usage

logger = logging.getLogger(__name__)


def provider_of(model: str) -> str:
    """Which API serves `model`. Anything not recognized is assumed Gemini,
    which is what every caller but disentangle passes."""
    if model.startswith(("gpt-", "o1", "o3", "o4")):
        return "openai"
    if model.startswith("claude-"):
        return "anthropic"
    return "gemini"


def make_client(model: str):
    """The SDK client for `model`. Raises RuntimeError without a key, so a run
    stops before it burns the other provider's budget on a typo."""
    provider = provider_of(model)
    if provider == "openai":
        key = openai_api_key()
        if not key:
            raise RuntimeError(f"{model} needs OPENAI_API_KEY (check .env)")
        from openai import OpenAI
        return OpenAI(api_key=key, timeout=GENAI_TIMEOUT_SEC)
    if provider == "anthropic":
        key = anthropic_api_key()
        if not key:
            raise RuntimeError(f"{model} needs ANTHROPIC_API_KEY (check .env)")
        from anthropic import Anthropic
        # An identity-linked key is refused without the workspace it acts in
        # ("anthropic-workspace-id is required"). An org key needs no header,
        # so send it only when we have one.
        ws = anthropic_workspace_id()
        return Anthropic(
            api_key=key, timeout=GENAI_TIMEOUT_SEC,
            default_headers={"anthropic-workspace-id": ws} if ws else None)
    key = api_key()
    if not key:
        raise RuntimeError(f"{model} needs GEMINI_API_KEY (check .env)")
    from google import genai
    from google.genai import types
    return genai.Client(
        api_key=key, http_options=types.HttpOptions(timeout=GENAI_TIMEOUT_SEC * 1000))


# OpenAI's strict structured output rejects a schema that leaves any object open,
# and requires every property to be required. Ours is written for Gemini, which
# wants neither. Patch a copy rather than the shared schema: The Gemini path
# still sends the original.
def _strict(schema: dict) -> dict:
    out = copy.deepcopy(schema)

    def walk(node):
        if not isinstance(node, dict):
            return
        if node.get("type") == "object":
            node["additionalProperties"] = False
            node["required"] = list(node.get("properties", {}))
        for child in (node.get("properties") or {}).values():
            walk(child)
        if "items" in node:
            walk(node["items"])

    walk(out)
    return out


class OutOfCredits(RuntimeError):
    """The API account has no credits left. No retry helps until someone pays,
    so a caller stops its run instead of waiting through its retries."""


# How each provider words it. api/ingest.py looks for OUT_OF_CREDITS_LOG.
_NO_CREDIT_MARKERS = ("no credits remaining", "insufficient_quota",
                      "credit balance is too low", "credits are depleted")
OUT_OF_CREDITS_LOG = "LLM account out of credits"

# provider -> since when its account is empty, unix seconds. In memory: A
# restart forgets it until the next call hits it again.
out_of_credits_since: dict[str, int] = {}


def note_credits(model: str, ok: bool) -> None:
    """Record whether the account behind `model` could pay for a call."""
    provider = provider_of(model)
    if ok:
        out_of_credits_since.pop(provider, None)
    else:
        out_of_credits_since.setdefault(provider, int(time.time()))


@contextmanager
def credit_watch(model: str) -> Iterator[None]:
    """Wrap one paid call to `model`, to keep `out_of_credits_since` current.

    Raises `OutOfCredits` if the call failed because the account is empty."""
    try:
        yield
    except Exception as e:
        if any(m in str(e).lower() for m in _NO_CREDIT_MARKERS):
            logger.error("%s (%s)", OUT_OF_CREDITS_LOG, model)
            note_credits(model, ok=False)
            raise OutOfCredits(str(e)) from e
        raise
    note_credits(model, ok=True)


def generate_json(client, model: str, prompt: str, schema: dict,
                  max_output_tokens: int, temperature: float,
                  effort: str | None = None):
    """One call → the parsed JSON object. Raises on a failed call or bad JSON,
    so the caller's existing retry loop still owns the retries. Raises
    OutOfCredits, which no retry fixes, when the account is empty.

    `effort` is how hard the model thinks: OpenAI's reasoning effort ("low"…),
    Gemini's thinking level ("minimal"…). None keeps the model's default.
    Anthropic ignores it."""
    provider = provider_of(model)
    with credit_watch(model):
        if provider == "openai":
            return _openai_json(client, model, prompt, schema, max_output_tokens,
                                temperature, effort)
        if provider == "anthropic":
            return _anthropic_json(client, model, prompt, schema,
                                   max_output_tokens, temperature)
        return _gemini_json(client, model, prompt, schema, max_output_tokens,
                            temperature, effort)


def stream_json(client, model: str, prompt: str, schema: dict,
                max_output_tokens: int, effort: str | None = None
                ) -> Iterator[str]:
    """generate_json's raw JSON text, in pieces as the model writes it. Only
    OpenAI streams: Any other provider yields the whole object in one piece."""
    if provider_of(model) != "openai":
        yield json.dumps(generate_json(client, model, prompt, schema,
                                       max_output_tokens, 0.0, effort))
        return
    with credit_watch(model), client.responses.stream(**_openai_args(
            model, prompt, schema, max_output_tokens, effort)) as s:
        for ev in s:
            if ev.type == "response.output_text.delta":
                yield ev.delta
        resp = s.get_final_response()
    _record(model, getattr(resp, "usage", None), "input_tokens", "output_tokens")


def _gemini_json(client, model, prompt, schema, max_output_tokens, temperature,
                 effort=None):
    from google.genai import types
    # `temperature` still works on 2.5 and 3.1. Gemini 3.6+ ignores it, and
    # Google says upcoming models reject it with 400 (mail, 2026-10-07): Drop it
    # here, and in the direct generate_content calls, before moving to one.
    # `thinking_level`, not the `thinking_budget` that mail also retires.
    thinking = ({"thinking_config": types.ThinkingConfig(thinking_level=effort)}
                if effort else {})
    resp = client.models.generate_content(
        model=model, contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json", response_schema=schema,
            max_output_tokens=max_output_tokens, temperature=temperature,
            **thinking))
    _record(model, getattr(resp, "usage_metadata", None), "prompt_token_count",
            "candidates_token_count")
    return genai_json.loads_lenient(resp.text)


def _openai_args(model, prompt, schema, max_output_tokens, effort) -> dict:
    args = dict(model=model, input=prompt, max_output_tokens=max_output_tokens,
                text={"format": {"type": "json_schema", "name": "result",
                                 "schema": _strict(schema), "strict": True}})
    if effort:
        args["reasoning"] = {"effort": effort}
    return args


def _openai_json(client, model, prompt, schema, max_output_tokens, temperature,
                 effort=None):
    # `temperature` is dropped, not forwarded: The GPT-5.x models reject it
    # outright ("Unsupported parameter"). Determinism comes from the strict
    # schema instead. The argument stays in the signature because the Gemini
    # path does use it.
    del temperature
    t0 = time.monotonic()
    resp = client.responses.create(
        **_openai_args(model, prompt, schema, max_output_tokens, effort))
    usage = getattr(resp, "usage", None)
    details = getattr(usage, "output_tokens_details", None)
    # api/ingest.py copies "llm call" lines to the journal. The SDK retries a
    # timeout itself, so this time includes its retries ("Retrying request").
    logger.info("llm call %s: %.1fs, %d in, %d out (%d reasoning)", model,
                time.monotonic() - t0, getattr(usage, "input_tokens", 0) or 0,
                getattr(usage, "output_tokens", 0) or 0,
                getattr(details, "reasoning_tokens", 0) or 0)
    _record(model, usage, "input_tokens", "output_tokens")
    return json.loads(resp.output_text)


def _anthropic_json(client, model, prompt, schema, max_output_tokens, temperature):
    # Claude has no JSON mode. A single tool, forced, IS the JSON mode: The tool
    # call's input is schema-checked by the API, so what comes back is already
    # the object we want and needs no parsing of prose around it.
    #
    # `temperature` is dropped here too. The Claude 5 SDK no longer accepts it
    # ("unexpected keyword argument"), the same way GPT-5.x rejects it.
    del temperature
    tool = {"name": "result", "description": "Return the result.",
            "input_schema": schema}
    resp = client.messages.create(
        model=model, max_tokens=max_output_tokens,
        tools=[tool], tool_choice={"type": "tool", "name": "result"},
        messages=[{"role": "user", "content": prompt}])
    _record(model, getattr(resp, "usage", None), "input_tokens", "output_tokens")
    for block in resp.content:
        if getattr(block, "type", None) == "tool_use":
            return _unstringify(block.input, schema)
    raise ValueError(f"{model} returned no tool_use block")


def _unstringify(obj, schema: dict):
    """Parse a structured field the model handed back as a JSON STRING.

    Anthropic's tool input is not strictly schema-validated the way OpenAI's
    strict mode is: measured on claude-sonnet-5, roughly one day in three came
    back with the whole `groups` array serialized into a string instead of
    nested. Same class of thing as genai_json.loads_lenient on the Gemini side,
    which is why it is handled rather than retried: The answer is right, only
    the wrapping is wrong.

    Only fields the schema says are array/object are touched, so a label that
    happens to look like JSON is left alone. The string it hands back is
    sometimes the WHOLE response repeated, so an array field that parses into an
    object is unwrapped once more."""
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except ValueError:
            return obj
    if not isinstance(obj, dict):
        return obj
    for name, sub in (schema.get("properties") or {}).items():
        if sub.get("type") not in ("array", "object") or name not in obj:
            continue
        val = _unstringify(obj[name], sub)
        # `{"groups": "{\"groups\": [...]}"}`: The array field held the entire
        # response again. Take the list back out of it.
        if sub.get("type") == "array" and isinstance(val, dict):
            val = next((v for v in val.values() if isinstance(v, list)), val)
        obj[name] = val
    return obj


def _record(model, usage, in_field: str, out_field: str) -> None:
    """Feed the run's cost tally. Never fatal: A missing usage block costs us an
    accurate report, not the result we already have."""
    if usage is None:
        return
    try:
        genai_usage.record_tokens(model, getattr(usage, in_field, 0) or 0,
                                  getattr(usage, out_field, 0) or 0)
    except Exception:
        logger.debug("could not record usage for %s", model, exc_info=True)
