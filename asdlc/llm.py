"""LLM providers behind one small interface.

* PlaybookProvider  - deterministic, offline. Replays reviewed responses from a
                      scenario playbook. Default: demos and CI never flake.
* AzureOpenAIProvider - real model via LangChain AzureChatOpenAI (JSON mode).
* OpenAIProvider    - real model via the OpenAI API directly (LangChain ChatOpenAI, JSON mode).
* LangfuseGatewayProvider - OpenAI models through the Langfuse AI Gateway (the OpenAI key lives in Langfuse).
* ResilientLLM      - bounded retries with backoff, then fallback provider.

Every response is validated against a per-role contract before any agent uses
it. The model never touches files: it only returns data.
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Optional

from . import tracing
from .context import StageError, TransientError
from .contracts import ContractError, normalize, shape_hint

# role -> required top-level keys of the JSON response (output contract)
CONTRACTS: dict[str, list[str]] = {
    "requirements": ["title", "functional", "nonfunctional", "acceptance", "assumptions", "out_of_scope", "entities"],
    "design": ["components", "decisions", "api_changes", "data_changes"],
    "planner": ["tasks"],
    "implementer": ["edits"],
    "repair": ["edits"],           # implementer's fix loop: same edit contract, sees the failing checks
    "threat_model": ["threats"],   # model-written only for free-text requirements (playbooks/custom.py)
}

# contract keys a model may leave out when it has nothing to say (they default to an empty list)
OPTIONAL_LISTS: dict[str, tuple[str, ...]] = {
    "requirements": ("nonfunctional", "assumptions", "out_of_scope", "entities"),
    "design": ("decisions", "api_changes", "data_changes"),
}

SYSTEM_PROMPTS = {
    "requirements": "You are a senior business analyst. Normalise the requirement into a precise engineering "
                    "spec. List every ambiguity as an assumption with a safe default. Reply with JSON only.",
    "design": "You are a staff software architect. Propose the minimal design change. Record each decision "
              "with alternatives considered. Reply with JSON only.",
    "planner": "You are a tech lead. Decompose into small tasks with explicit dependencies, files touched and "
               "risk (low/medium/high). Reply with JSON only.",
    "implementer": "You are a careful senior engineer. Return edits as JSON: {edits:[{path, op: create|replace|"
                   "append, find, content}]}. 'find' must match the current file exactly once. Follow 'context': keep the "
                   "names the existing code uses (e.g. path parameters) and keep openapi.yaml in step with the "
                   "routes. Never add "
                   "secrets, eval/exec, shell=True or string-formatted SQL. Reply with JSON only.",
    "repair": "You are a careful senior engineer fixing a change that fails its checks. You get the failing "
              "checks (test names, test output, API contract drift), the current files and the requirement. "
              "Return {explanation, edits:[{path, op: create|replace|append, find, content}]} with the smallest "
              "edits that make every check pass. Fix the code or a wrong test, but never delete, skip or weaken a "
              "test that checks the requirement. Keep the names the existing code uses (e.g. the {code} path "
              "parameter); openapi.yaml must list exactly the routes in shortener/api.py. 'find' must match the "
              "current file exactly once. Never add secrets, eval/exec, shell=True or string-formatted SQL. "
              "Reply with JSON only.",
    "threat_model": "You are an application security engineer. Build a STRIDE-lite threat model for the spec and "
                    "plan: {threats:[{threat, stride, severity: low|medium|high, mitigation, task}]} where 'task' "
                    "is the id of the plan task that mitigates it (or null). Reply with JSON only.",
}


def messages(role: str, payload: dict) -> list[dict]:
    """The chat messages a model sees for one request (also what the offline replay stands in for)."""
    return [{"role": "system", "content": SYSTEM_PROMPTS[role] + f" Required keys: {CONTRACTS[role]}." + shape_hint(role)},
            {"role": "user", "content": json.dumps(payload, default=str)[:60000]}]


def validate_contract(role: str, data: object) -> dict:
    """Repair the shapes a real model commonly returns (asdlc/contracts.py), then check the required keys.

    ContractError is transient: ResilientLLM asks the model again, then falls back (or the stage fails with
    a message that says which field was wrong, instead of a crash deep inside an agent)."""
    if not isinstance(data, dict):
        raise ContractError(f"{role}: model output is not a JSON object")
    missing = [k for k in CONTRACTS.get(role, []) if k not in data and k not in OPTIONAL_LISTS.get(role, ())]
    if missing:
        raise ContractError(f"{role}: model output missing keys {missing}")
    return normalize(role, data)


class PlaybookProvider:
    name = "playbook-offline"

    def __init__(self, playbook) -> None:
        self.playbook = playbook

    def generate(self, role: str, payload: dict, ctx) -> dict:
        result = self.playbook.respond(role, payload, ctx)
        tracing.llm_generation("replay-playbook", self.name, messages(role, payload), result)
        return result


def http_detail(err) -> str:
    """' for POST <url> (model m): <body> [request id]' for an HTTP error, so a 404 or 401 says what was called.
    The key is never part of it (it travels in a header); the body is masked like traces are."""
    parts = []
    request = getattr(err, "request", None)
    if request is not None:
        parts.append(f" for {request.method} {request.url}")
    response = getattr(err, "response", None)
    if response is not None:
        try:
            body = " ".join(response.text.split())[:400]
        except Exception:  # noqa: BLE001 - a body we cannot read adds nothing
            body = ""
        if body:
            parts.append(f": {tracing.mask_text(body)}")
        rid = response.headers.get("langfuse-request-id") or response.headers.get("x-request-id")
        if rid:
            parts.append(f" [request id {rid}]")
    return "".join(parts)


class _ChatJSONProvider:
    """A LangChain chat model in JSON mode. Retries are left to ResilientLLM (client max_retries=0) so the
    circuit breaker sees every failure. With Langfuse tracing on, each call is a nested generation."""
    name = "chat-model"
    run_name = "call-chat-model"

    def __init__(self, chat, model: str) -> None:
        self.model = model
        self.chat = chat.bind(response_format={"type": "json_object"})
        self._local = threading.local()        # usage of this thread's last call (stages run in parallel)

    @property
    def last_usage(self) -> Optional[dict]:
        return getattr(self._local, "usage", None)

    def generate(self, role: str, payload: dict, ctx) -> dict:
        import openai
        self._local.usage = None
        try:
            config = {"run_name": self.run_name, "callbacks": tracing.llm_callbacks(),
                      "metadata": {"role": role, "model": self.model, "provider": self.name}}
            msg = tracing.outside_graph_callbacks(self.chat.invoke, messages(role, payload), config=config)
        except (openai.APITimeoutError, openai.APIConnectionError) as err:
            raise TransientError(f"{self.name} unreachable: {type(err).__name__}") from None
        except openai.APIStatusError as err:
            detail = f"{self.name} HTTP {err.status_code}{http_detail(err)}"
            if err.status_code in (408, 429) or err.status_code >= 500:
                raise TransientError(detail) from None
            raise StageError(detail) from None
        usage = getattr(msg, "usage_metadata", None) or {}
        self._local.usage = {k: int(usage[k]) for k in ("input_tokens", "output_tokens", "total_tokens")
                             if isinstance(usage.get(k), (int, float))} or None
        try:
            return json.loads(msg.content)
        except (TypeError, ValueError):
            raise ContractError(f"{self.name} returned content that is not valid JSON") from None


class AzureOpenAIProvider(_ChatJSONProvider):
    """Real model: Azure OpenAI through LangChain's AzureChatOpenAI (JSON mode)."""
    name = "azure-openai"
    run_name = "call-azure-openai"
    ENV = ("AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_DEPLOYMENT")

    def __init__(self, endpoint: str, api_key: str, deployment: str, api_version: str = "2024-10-21",
                 timeout: float = 60.0) -> None:
        from langchain_openai import AzureChatOpenAI   # imported lazily: offline mode needs no SDK
        self.deployment = deployment
        super().__init__(AzureChatOpenAI(azure_endpoint=endpoint, api_key=api_key, azure_deployment=deployment,
                                         api_version=api_version, temperature=0, timeout=timeout, max_retries=0),
                         deployment)

    @classmethod
    def configured(cls) -> bool:
        return all(os.environ.get(v) for v in cls.ENV)

    @classmethod
    def from_env(cls) -> Optional["AzureOpenAIProvider"]:
        if not cls.configured():
            return None
        return cls(os.environ["AZURE_OPENAI_ENDPOINT"], os.environ["AZURE_OPENAI_API_KEY"],
                   os.environ["AZURE_OPENAI_DEPLOYMENT"], os.environ.get("AZURE_OPENAI_API_VERSION", "2024-10-21"))


class OpenAIProvider(_ChatJSONProvider):
    """Real model: the OpenAI API directly, through LangChain's ChatOpenAI (JSON mode).

    OPENAI_API_KEY (required), OPENAI_MODEL (default below), OPENAI_BASE_URL (optional: a proxy or an
    OpenAI-compatible endpoint). No temperature is sent: current OpenAI reasoning models only accept the default.
    """
    name = "openai"
    run_name = "call-openai"
    ENV = ("OPENAI_API_KEY",)
    DEFAULT_MODEL = "gpt-6.2-sol"

    def __init__(self, api_key: str, model: str = DEFAULT_MODEL, base_url: Optional[str] = None,
                 timeout: float = 120.0) -> None:
        from langchain_openai import ChatOpenAI        # imported lazily: offline mode needs no SDK
        kwargs = {"base_url": base_url} if base_url else {}
        super().__init__(ChatOpenAI(model=model, api_key=api_key, timeout=timeout, max_retries=0, **kwargs), model)

    @classmethod
    def configured(cls) -> bool:
        return bool(os.environ.get("OPENAI_API_KEY"))

    @classmethod
    def from_env(cls) -> Optional["OpenAIProvider"]:
        if not cls.configured():
            return None
        return cls(os.environ["OPENAI_API_KEY"], os.environ.get("OPENAI_MODEL") or cls.DEFAULT_MODEL,
                   os.environ.get("OPENAI_BASE_URL") or None)


class LangfuseGatewayProvider(OpenAIProvider):
    """OpenAI models through the Langfuse AI Gateway: Chat Completions at <host>/openai/v1/chat/completions.

    LANGFUSE_GATEWAY_HOST (your region's host, e.g. https://gateway.us.cloud.langfuse.com; a key only works on
    its own region's host) and LANGFUSE_GATEWAY_KEY (sent as the Bearer token in place of a provider key). The
    real OpenAI key is stored in Langfuse, in the gateway's OPENAI connection, never on this machine.

    Gateway model IDs are "<connection>:<model>", e.g. "openai-prod:gpt-6.2-sol". LANGFUSE_GATEWAY_MODEL sets
    one directly. Otherwise OPENAI_MODEL (or the default) is looked up in GET <host>/openai/v1/models on the
    first call and the matching ID is used; if none matches, the error lists the IDs the gateway offers.
    """
    name = "langfuse-gateway"
    run_name = "call-langfuse-gateway"
    ENV = ("LANGFUSE_GATEWAY_HOST", "LANGFUSE_GATEWAY_KEY")

    def __init__(self, api_key: str, model: str = OpenAIProvider.DEFAULT_MODEL, base_url: Optional[str] = None,
                 timeout: float = 120.0) -> None:
        self._key, self._base, self._timeout = api_key, base_url or "", timeout
        self._resolved = ":" in model           # a full "<connection>:<model>" ID needs no lookup
        self._lock = threading.Lock()
        super().__init__(api_key, model, base_url, timeout)

    @staticmethod
    def base_url(host: str) -> str:
        host = host.strip().rstrip("/")
        for suffix in ("/openai/v1", "/openai"):
            if host.endswith(suffix):
                host = host[: -len(suffix)]
        return host + "/openai/v1"

    @classmethod
    def configured(cls) -> bool:
        return all(os.environ.get(v) for v in cls.ENV)

    @classmethod
    def from_env(cls) -> Optional["LangfuseGatewayProvider"]:
        if not cls.configured():
            return None
        model = os.environ.get("LANGFUSE_GATEWAY_MODEL") or os.environ.get("OPENAI_MODEL") or cls.DEFAULT_MODEL
        return cls(os.environ["LANGFUSE_GATEWAY_KEY"], model, cls.base_url(os.environ["LANGFUSE_GATEWAY_HOST"]))

    def list_models(self) -> list[str]:
        import httpx
        url = self._base.rstrip("/") + "/models"
        try:
            resp = httpx.get(url, headers={"Authorization": f"Bearer {self._key}"}, timeout=15.0)
        except httpx.HTTPError as err:
            raise TransientError(f"{self.name} unreachable: {type(err).__name__} for GET {url}") from None
        if resp.status_code != 200:
            body = tracing.mask_text(" ".join(resp.text.split())[:300])
            hint = " (is the gateway key for this region's host?)" if resp.status_code in (401, 403) else ""
            raise StageError(f"{self.name} HTTP {resp.status_code} for GET {url}: {body}{hint}")
        try:
            data = resp.json().get("data", [])
            return [m["id"] for m in data if isinstance(m, dict) and isinstance(m.get("id"), str)]
        except (ValueError, AttributeError):
            raise StageError(f"{self.name}: GET {url} did not return a model list") from None

    def resolve_model(self) -> str:
        """Turn a plain model name into the gateway's '<connection>:<model>' ID (once)."""
        with self._lock:
            if self._resolved:
                return self.model
            ids = self.list_models()
            matches = [i for i in ids if i == self.model or i.split(":", 1)[-1] == self.model]
            if len(matches) != 1:
                offered = ", ".join(ids[:25]) or "none (add an OPENAI connection and enable models in Langfuse)"
                why = "matches several gateway models" if matches else (
                    "is not offered to this key by the gateway (check the model is under Connections & Models and "
                    "allowed by the access policy, e.g. 'Only allow models with a price')")
                raise StageError(f"{self.name}: model '{self.model}' {why}. Set LANGFUSE_GATEWAY_MODEL to one of: "
                                 f"{offered}")
            from langchain_openai import ChatOpenAI
            self.model = matches[0]
            self.chat = ChatOpenAI(model=self.model, api_key=self._key, base_url=self._base, timeout=self._timeout,
                                   max_retries=0).bind(response_format={"type": "json_object"})
            self._resolved = True
            return self.model

    def generate(self, role: str, payload: dict, ctx) -> dict:
        self.resolve_model()
        return super().generate(role, payload, ctx)


class OutageProvider:
    """Fault injection: simulates a model endpoint that is down."""
    name = "simulated-outage"

    def generate(self, role: str, payload: dict, ctx) -> dict:
        raise TransientError("LLM endpoint timeout (injected fault)")


class ResilientLLM:
    """Retry with exponential backoff -> circuit breaker -> fallback provider.

    After `breaker_threshold` consecutive failed calls the circuit opens and calls go
    straight to the fallback for `cooldown_s` seconds (no wasted retries during an outage).
    Then one trial call is allowed (half-open); success closes the circuit again.
    """

    def __init__(self, primary, fallback=None, max_retries: int = 2, backoff: float = 0.05,
                 breaker_threshold: int = 2, cooldown_s: float = 30.0) -> None:
        self.primary, self.fallback = primary, fallback
        self.max_retries, self.backoff = max_retries, backoff
        self.breaker_threshold, self.cooldown_s = breaker_threshold, cooldown_s
        self._consecutive_failures = 0
        self._opened_at: Optional[float] = None
        self._lock = __import__("threading").Lock()

    @property
    def name(self) -> str:
        return self.primary.name + (f" -> fallback:{self.fallback.name}" if self.fallback else "")

    def _circuit_open(self) -> bool:
        with self._lock:
            return self._opened_at is not None and time.monotonic() - self._opened_at < self.cooldown_s

    def _on_result(self, ok: bool, ctx, stage: str) -> None:
        with self._lock:
            if ok:
                self._consecutive_failures, self._opened_at = 0, None
                return
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.breaker_threshold and self._opened_at is None:
                self._opened_at = time.monotonic()
                opened = True
            else:
                opened = False
        if opened:
            ctx.audit.record("circuit_opened", stage, provider=self.primary.name, cooldown_s=self.cooldown_s)
            tracing.event("open-circuit-breaker", "WARNING", provider=self.primary.name, cooldown_s=self.cooldown_s)

    def generate(self, role: str, payload: dict, ctx, stage: str = "") -> dict:
        with tracing.llm_request(role, stage, payload) as obs:
            result, provider = self._generate(role, payload, ctx, stage)
            if obs is not None:
                fell_back = self.fallback is not None and provider == self.fallback.name
                obs.update(output=result, metadata={"stage": stage, "provider": provider},
                           level="WARNING" if fell_back else None,
                           status_message=f"fell back to {provider}" if fell_back else None)
            return result

    def _generate(self, role: str, payload: dict, ctx, stage: str) -> tuple[dict, str]:
        last: Optional[Exception] = None
        if not self._circuit_open():
            for attempt in range(self.max_retries + 1):
                started = time.monotonic()
                try:
                    result = validate_contract(role, self.primary.generate(role, payload, ctx))
                    self._on_result(True, ctx, stage)
                    _record_call(ctx, stage, role, self.primary, started)
                    return result, self.primary.name
                except TransientError as err:
                    last = err
                    ctx.audit.record("llm_retry", stage, provider=self.primary.name, attempt=attempt + 1,
                                     error=str(err))
                    tracing.event("retry-llm-call", "WARNING", provider=self.primary.name, attempt=attempt + 1,
                                  error=str(err))
                    if attempt < self.max_retries:
                        ctx.metrics.inc("retries")
                        time.sleep(self.backoff * (2 ** attempt))
            self._on_result(False, ctx, stage)
        else:
            last = TransientError("circuit open")
        if self.fallback is None:
            raise TransientError(f"model call failed after retries: {last}")
        ctx.audit.record("llm_fallback", stage, from_provider=self.primary.name, to_provider=self.fallback.name,
                         reason=str(last))
        ctx.metrics.inc("fallbacks")
        started = time.monotonic()
        result = validate_contract(role, self.fallback.generate(role, payload, ctx))
        _record_call(ctx, stage, role, self.fallback, started, fallback=True)
        return result, self.fallback.name


def _record_call(ctx, stage: str, role: str, provider, started: float, fallback: bool = False) -> None:
    """Audit one successful model call: provider, model, duration, token usage (live activity panel, metrics)."""
    data = {"role": role, "provider": provider.name, "model": getattr(provider, "model", None),
            "seconds": round(time.monotonic() - started, 3), "fallback": fallback}
    usage = getattr(provider, "last_usage", None)
    if usage:
        data["tokens"] = usage
    ctx.audit.record("llm_call", stage or None, **data)
