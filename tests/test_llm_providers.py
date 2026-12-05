"""Real-model providers (OpenAI direct and Azure OpenAI): configuration, JSON mode and error mapping. No network."""

import os
import unittest
from unittest import mock

import httpx
import openai
from langchain_core.messages import AIMessage

from asdlc import llm
from asdlc.context import StageError, TransientError


def status_error(code):
    request = httpx.Request("POST", "https://api.example/v1/chat/completions")
    return openai.APIStatusError("boom", response=httpx.Response(code, request=request), body=None)


class OpenAIProviderTests(unittest.TestCase):
    def test_from_env(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "", "OPENAI_MODEL": "", "OPENAI_BASE_URL": ""}):
            self.assertFalse(llm.OpenAIProvider.configured())
            self.assertIsNone(llm.OpenAIProvider.from_env())
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test", "OPENAI_MODEL": "", "OPENAI_BASE_URL": ""}):
            p = llm.OpenAIProvider.from_env()
        self.assertEqual(p.model, llm.OpenAIProvider.DEFAULT_MODEL)
        self.assertEqual(p.chat.bound.model_name, llm.OpenAIProvider.DEFAULT_MODEL)
        self.assertIsNone(p.chat.bound.temperature)            # reasoning models only accept the default
        self.assertEqual(p.chat.bound.max_retries, 0)           # ResilientLLM owns retries
        self.assertEqual(p.chat.kwargs["response_format"], {"type": "json_object"})
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test", "OPENAI_MODEL": "my-model",
                                          "OPENAI_BASE_URL": "https://proxy.example/v1"}):
            p = llm.OpenAIProvider.from_env()
        self.assertEqual(p.chat.bound.model_name, "my-model")
        self.assertEqual(p.chat.bound.openai_api_base, "https://proxy.example/v1")

    def test_generate_parses_json_and_names_the_trace_span(self):
        p = llm.OpenAIProvider("sk-test")
        with mock.patch("asdlc.llm.tracing.outside_graph_callbacks",
                        return_value=AIMessage(content='{"tasks": []}')) as call:
            self.assertEqual(p.generate("planner", {"x": 1}, None), {"tasks": []})
        config = call.call_args.kwargs["config"]
        self.assertEqual(config["run_name"], "call-openai")
        self.assertEqual(config["metadata"]["provider"], "openai")

    def test_errors_map_to_retry_or_stop(self):
        p = llm.OpenAIProvider("sk-test")
        for err, kind in [(status_error(429), TransientError), (status_error(503), TransientError),
                          (status_error(401), StageError),
                          (openai.APIConnectionError(request=httpx.Request("POST", "https://x")), TransientError)]:
            with mock.patch("asdlc.llm.tracing.outside_graph_callbacks", side_effect=err):
                with self.assertRaises(kind):
                    p.generate("planner", {}, None)
        with mock.patch("asdlc.llm.tracing.outside_graph_callbacks", return_value=AIMessage(content="not json")):
            with self.assertRaisesRegex(TransientError, "openai returned content that is not valid JSON"):
                p.generate("planner", {}, None)


class AzureProviderTests(unittest.TestCase):
    def test_still_configured_from_env(self):
        env = {"AZURE_OPENAI_ENDPOINT": "https://r.openai.azure.com", "AZURE_OPENAI_API_KEY": "k",
               "AZURE_OPENAI_DEPLOYMENT": "dep"}
        with mock.patch.dict(os.environ, env):
            p = llm.AzureOpenAIProvider.from_env()
        self.assertEqual((p.name, p.run_name, p.deployment), ("azure-openai", "call-azure-openai", "dep"))
        self.assertEqual(p.chat.bound.temperature, 0)


if __name__ == "__main__":
    unittest.main()
