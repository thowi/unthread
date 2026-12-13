#!/usr/bin/env python3
"""llm_provider: What each provider's call carries. The SDK clients are mocks,
so no paid call is made.

    uv run --with pytest pytest test_llm_provider.py
"""
from __future__ import annotations

import unittest
from unittest import mock

import llm_provider

SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}}


def _openai():
    client = mock.Mock()
    client.responses.create.return_value = mock.Mock(output_text='{"a": "x"}')
    return client


def _gemini():
    client = mock.Mock()
    client.models.generate_content.return_value = mock.Mock(text='{"a": "x"}')
    return client


class Effort(unittest.TestCase):
    def test_openai_sends_the_effort_as_reasoning(self):
        client = _openai()
        v = llm_provider.generate_json(client, "gpt-6-luna", "p", SCHEMA, 100, 0.0,
                                       effort="low")
        self.assertEqual(v, {"a": "x"})
        kw = client.responses.create.call_args.kwargs
        self.assertEqual(kw["reasoning"], {"effort": "low"})
        self.assertNotIn("temperature", kw)

    def test_without_an_effort_the_calls_are_unchanged(self):
        client = _openai()
        llm_provider.generate_json(client, "gpt-6-luna", "p", SCHEMA, 100, 0.0)
        self.assertNotIn("reasoning", client.responses.create.call_args.kwargs)
        client = _gemini()
        llm_provider.generate_json(client, "gemini-3.1-flash-lite", "p", SCHEMA,
                                   100, 0.0)
        config = client.models.generate_content.call_args.kwargs["config"]
        self.assertIsNone(config.thinking_config)

    def test_gemini_sends_the_effort_as_thinking_level(self):
        client = _gemini()
        llm_provider.generate_json(client, "gemini-3.1-flash-lite", "p", SCHEMA,
                                   100, 0.0, effort="minimal")
        config = client.models.generate_content.call_args.kwargs["config"]
        self.assertEqual(config.thinking_config.thinking_level.lower(), "minimal")
        self.assertIsNone(config.thinking_config.thinking_budget)


class Stream(unittest.TestCase):
    def test_openai_yields_the_text_deltas_with_the_effort(self):
        client = mock.MagicMock()
        s = client.responses.stream.return_value.__enter__.return_value
        s.__iter__.return_value = iter([
            mock.Mock(type="response.created"),
            mock.Mock(type="response.output_text.delta", delta='{"a": '),
            mock.Mock(type="response.output_text.delta", delta='"x"}')])
        s.get_final_response.return_value = mock.Mock(usage=None)
        out = list(llm_provider.stream_json(client, "gpt-6-luna", "p", SCHEMA, 100,
                                            effort="low"))
        self.assertEqual(out, ['{"a": ', '"x"}'])
        kw = client.responses.stream.call_args.kwargs
        self.assertEqual(kw["reasoning"], {"effort": "low"})

    def test_other_providers_yield_the_whole_object_at_once(self):
        out = list(llm_provider.stream_json(_gemini(), "gemini-3.1-flash-lite", "p",
                                            SCHEMA, 100))
        self.assertEqual(out, ['{"a": "x"}'])


if __name__ == "__main__":
    unittest.main()
