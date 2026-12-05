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


def http_response(code, body, url="https://gw.example/openai/v1/models", headers=None):
    return httpx.Response(code, text=body if isinstance(body, str) else None,
                          json=None if isinstance(body, str) else body, headers=headers,
                          request=httpx.Request("GET", url))


class LangfuseGatewayProviderTests(unittest.TestCase):
    ENV = {"LANGFUSE_GATEWAY_HOST": "https://gateway.us.cloud.langfuse.com", "LANGFUSE_GATEWAY_KEY": "gw-test",
           "LANGFUSE_GATEWAY_MODEL": "", "OPENAI_MODEL": "", "OPENAI_API_KEY": ""}
    MODELS = {"object": "list", "data": [{"id": "openai-prod:gpt-6.2-sol"}, {"id": "openai-prod:gpt-6-luna"}]}

    def test_needs_host_and_key(self):
        with mock.patch.dict(os.environ, {**self.ENV, "LANGFUSE_GATEWAY_KEY": ""}):
            self.assertIsNone(llm.LangfuseGatewayProvider.from_env())
        with mock.patch.dict(os.environ, {**self.ENV, "LANGFUSE_GATEWAY_HOST": ""}):
            self.assertIsNone(llm.LangfuseGatewayProvider.from_env())

    def test_calls_chat_completions_at_openai_v1_with_the_gateway_key(self):
        with mock.patch.dict(os.environ, self.ENV):          # no OpenAI key on this machine
            p = llm.LangfuseGatewayProvider.from_env()
        self.assertEqual(p.chat.bound.openai_api_base, "https://gateway.us.cloud.langfuse.com/openai/v1")
        self.assertEqual(p.chat.bound.openai_api_key.get_secret_value(), "gw-test")
        self.assertEqual(p.chat.kwargs["response_format"], {"type": "json_object"})
        self.assertEqual((p.name, p.run_name), ("langfuse-gateway", "call-langfuse-gateway"))

    def test_base_url_forms(self):
        for host in ("https://gateway.cloud.langfuse.com", "https://gateway.cloud.langfuse.com/",
                     "https://gateway.cloud.langfuse.com/openai", "https://gateway.cloud.langfuse.com/openai/",
                     "https://gateway.cloud.langfuse.com/openai/v1", " https://gateway.cloud.langfuse.com/openai/v1/"):
            self.assertEqual(llm.LangfuseGatewayProvider.base_url(host), "https://gateway.cloud.langfuse.com/openai/v1")

    def test_plain_model_name_is_resolved_to_the_gateway_id(self):
        with mock.patch.dict(os.environ, {**self.ENV, "OPENAI_MODEL": "gpt-6-luna"}):
            p = llm.LangfuseGatewayProvider.from_env()
        with mock.patch("httpx.get", return_value=http_response(200, self.MODELS)) as get:
            self.assertEqual(p.resolve_model(), "openai-prod:gpt-6-luna")
            self.assertEqual(p.resolve_model(), "openai-prod:gpt-6-luna")   # looked up once
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.args[0], "https://gateway.us.cloud.langfuse.com/openai/v1/models")
        self.assertEqual(get.call_args.kwargs["headers"], {"Authorization": "Bearer gw-test"})
        self.assertEqual(p.chat.bound.model_name, "openai-prod:gpt-6-luna")
        self.assertEqual(p.chat.bound.openai_api_base, "https://gateway.us.cloud.langfuse.com/openai/v1")

    def test_full_gateway_model_id_needs_no_lookup(self):
        with mock.patch.dict(os.environ, {**self.ENV, "LANGFUSE_GATEWAY_MODEL": "team-openai:gpt-6.2-astra"}):
            p = llm.LangfuseGatewayProvider.from_env()
        with mock.patch("httpx.get") as get:
            self.assertEqual(p.resolve_model(), "team-openai:gpt-6.2-astra")
        get.assert_not_called()

    def test_unknown_model_lists_what_the_gateway_offers(self):
        with mock.patch.dict(os.environ, {**self.ENV, "OPENAI_MODEL": "gpt-9"}):
            p = llm.LangfuseGatewayProvider.from_env()
        with mock.patch("httpx.get", return_value=http_response(200, self.MODELS)):
            with self.assertRaisesRegex(StageError, r"model 'gpt-9' is not offered to this key by the gateway .*\. Set "
                                                    r"LANGFUSE_GATEWAY_MODEL to one of: openai-prod:gpt-6.2-sol, "
                                                    r"openai-prod:gpt-6-luna"):
                p.generate("planner", {}, None)
        with mock.patch("httpx.get", return_value=http_response(200, {"data": []})):
            with self.assertRaisesRegex(StageError, "add an OPENAI connection"):
                p.resolve_model()
        with mock.patch("httpx.get", return_value=http_response(401, '{"error": "invalid key"}')):
            with self.assertRaisesRegex(StageError, r"HTTP 401 for GET .*/openai/v1/models: .*invalid key.*region"):
                p.resolve_model()

    def test_http_errors_show_url_body_and_request_id(self):
        p = llm.LangfuseGatewayProvider("gw-test", "openai-prod:gpt-6.2-sol", "https://gw.example/openai/v1")
        request = httpx.Request("POST", "https://gw.example/openai/v1/chat/completions")
        response = httpx.Response(404, text='{"error":{"message":"model not found"}}', request=request,
                                  headers={"langfuse-request-id": "req_123"})
        err = openai.NotFoundError("not found", response=response, body=None)
        with mock.patch("asdlc.llm.tracing.outside_graph_callbacks", side_effect=err):
            with self.assertRaises(StageError) as cm:
                p.generate("planner", {}, None)
        msg = str(cm.exception)
        self.assertIn("langfuse-gateway HTTP 404 for POST https://gw.example/openai/v1/chat/completions", msg)
        self.assertIn("model not found", msg)
        self.assertIn("[request id req_123]", msg)
        self.assertNotIn("gw-test", msg)

    def test_usage_and_retry_like_openai(self):
        p = llm.LangfuseGatewayProvider("gw-test", "openai-prod:gpt-6.2-sol", "https://gw.example/openai/v1")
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
