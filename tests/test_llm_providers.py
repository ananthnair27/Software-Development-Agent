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


class LangfuseGatewayProviderTests(unittest.TestCase):
    ENV = {"LANGFUSE_GATEWAY_HOST": "https://gateway.us.cloud.langfuse.com", "LANGFUSE_GATEWAY_KEY": "gw-test",
           "OPENAI_MODEL": "", "OPENAI_API_KEY": ""}

    def test_needs_host_and_key(self):
        with mock.patch.dict(os.environ, {**self.ENV, "LANGFUSE_GATEWAY_KEY": ""}):
            self.assertIsNone(llm.LangfuseGatewayProvider.from_env())
        with mock.patch.dict(os.environ, {**self.ENV, "LANGFUSE_GATEWAY_HOST": ""}):
            self.assertIsNone(llm.LangfuseGatewayProvider.from_env())

    def test_calls_openai_models_at_the_gateway_with_the_gateway_key(self):
        with mock.patch.dict(os.environ, self.ENV):          # no OpenAI key on this machine
            p = llm.LangfuseGatewayProvider.from_env()
        self.assertEqual(p.chat.bound.openai_api_base, "https://gateway.us.cloud.langfuse.com/openai/")
        self.assertEqual(p.chat.bound.openai_api_key.get_secret_value(), "gw-test")
        self.assertEqual(p.chat.bound.model_name, llm.OpenAIProvider.DEFAULT_MODEL)
        self.assertEqual(p.chat.kwargs["response_format"], {"type": "json_object"})
        self.assertEqual((p.name, p.run_name), ("langfuse-gateway", "call-langfuse-gateway"))
        with mock.patch.dict(os.environ, {**self.ENV, "OPENAI_MODEL": "gpt-6-luna"}):
            self.assertEqual(llm.LangfuseGatewayProvider.from_env().chat.bound.model_name, "gpt-6-luna")

    def test_base_url_forms(self):
        for host in ("https://gateway.cloud.langfuse.com", "https://gateway.cloud.langfuse.com/",
                     "https://gateway.cloud.langfuse.com/openai", "https://gateway.cloud.langfuse.com/openai/"):
            self.assertEqual(llm.LangfuseGatewayProvider.base_url(host), "https://gateway.cloud.langfuse.com/openai/")

    def test_errors_and_usage_like_openai(self):
        p = llm.LangfuseGatewayProvider("gw-test", base_url="https://gw.example/openai/")
        msg = AIMessage(content='{"tasks": []}', usage_metadata={"input_tokens": 10, "output_tokens": 5,
                                                                   "total_tokens": 15})
        with mock.patch("asdlc.llm.tracing.outside_graph_callbacks", return_value=msg) as call:
            self.assertEqual(p.generate("planner", {}, None), {"tasks": []})
        self.assertEqual(call.call_args.kwargs["config"]["run_name"], "call-langfuse-gateway")
        self.assertEqual(p.last_usage["total_tokens"], 15)
        with mock.patch("asdlc.llm.tracing.outside_graph_callbacks", side_effect=status_error(429)):
            with self.assertRaisesRegex(TransientError, "langfuse-gateway HTTP 429"):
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
