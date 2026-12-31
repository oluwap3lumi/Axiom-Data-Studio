"""Provider adapters for the copilot.

Messages use neutral blocks: ``text``, ``tool_use`` (id, name, input) and ``tool_result``
(tool_use_id, content, is_error). An adapter may add its own opaque blocks to assistant turns
(Claude's thinking and fallback blocks); they are stored and replayed unchanged.

Adapters only transport messages. They never execute tools and never see the database, the
service token or file paths.
"""

from __future__ import annotations

import importlib
import json
import os
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlsplit

from axiom_api.settings import Settings

Block = dict[str, Any]


@dataclass
class ProviderTurn:
    content: list[Block]
    stop_reason: str
    input_tokens: int
    output_tokens: int
    model: str


@dataclass
class ProviderError(Exception):
    """A provider failure with a message that is safe to show (no key, no response body)."""

    code: str
    message: str

    def __str__(self) -> str:
        return self.message


@dataclass
class ProviderInfo:
    name: str
    title: str
    model: str
    external: bool
    destination: str
    # USD per million tokens (input, output); None when unknown.
    prices: tuple[float, float] | None = None


class Provider(Protocol):
    info: ProviderInfo

    def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        timeout_s: float,
    ) -> ProviderTurn: ...


# --- Anthropic ----------------------------------------------------------------------------
ANTHROPIC_DEFAULT_MODEL = "claude-opus-5-5"
# List prices in USD per million tokens (checked 2026-12); override with AXIOM_AI_PRICE_*.
ANTHROPIC_PRICES = {"claude-opus-5-5": (4.0, 20.0)}
FALLBACK_BETA = "server-side-fallback-2026-07-01"


def replayable(content: list[Block]) -> list[Block]:
    """Content to store and echo. After a refusal fallback, the declined model's thinking and
    tool calls (before the last ``fallback`` block) must be left out and never executed."""
    last = max((i for i, b in enumerate(content) if b.get("type") == "fallback"), default=-1)
    return [b for i, b in enumerate(content) if i >= last or b.get("type") in ("text", "fallback")]


class AnthropicProvider:
    def __init__(
        self, model: str, *, effort: str = "medium", fallbacks: bool = True, client: Any = None
    ) -> None:
        base = os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
        self.info = ProviderInfo(
            name="anthropic",
            title="Anthropic (Claude)",
            model=model,
            external=True,
            destination=urlsplit(base).hostname or "unknown host",
            prices=ANTHROPIC_PRICES.get(model),
        )
        self.effort, self.fallbacks, self._client = effort, fallbacks, client

    def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        timeout_s: float,
    ) -> ProviderTurn:
        sdk: Any = importlib.import_module("anthropic")
        extra: dict[str, Any] = (
            {"betas": [FALLBACK_BETA], "fallbacks": "default"} if self.fallbacks else {}
        )
        try:
            # Credentials come from the SDK's own lookup (ANTHROPIC_API_KEY or `ant auth login`),
            # or from ANTHROPIC_API_KEY_FILE (ADR-025: a secret manager's file).
            if self._client is None:
                from axiom_api.secret_sources import read_secret  # noqa: PLC0415

                key = read_secret("ANTHROPIC_API_KEY") if _key_file_set() else None
                self._client = sdk.Anthropic(max_retries=1, **({"api_key": key} if key else {}))
            res = self._client.with_options(timeout=timeout_s).beta.messages.create(
                model=self.info.model,
                max_tokens=max_tokens,
                system=system,
                messages=messages,
                tools=tools,
                output_config={"effort": self.effort},
                **extra,
            )
        except (sdk.AuthenticationError, sdk.CredentialsError) as exc:
            raise ProviderError("ai_credentials", NO_CREDENTIALS) from exc
        except sdk.PermissionDeniedError as exc:
            raise ProviderError(
                "ai_permission", "Anthropic refused access for these credentials."
            ) from exc
        except sdk.RateLimitError as exc:
            raise ProviderError(
                "ai_rate_limited", "Anthropic's rate limit was reached. Try again later."
            ) from exc
        except sdk.APIStatusError as exc:
            raise ProviderError(
                "ai_provider_error", f"Anthropic returned an error (HTTP {exc.status_code})."
            ) from exc
        except sdk.APIConnectionError as exc:  # includes timeouts
            raise ProviderError(
                "ai_unreachable", "Anthropic could not be reached or did not answer in time."
            ) from exc
        except (sdk.AnthropicError, TypeError) as exc:
            # The SDK reports missing credentials this way when it builds the request.
            raise ProviderError("ai_credentials", NO_CREDENTIALS) from exc
        raw = res.to_dict()
        u = raw["usage"]
        return ProviderTurn(
            content=replayable(raw["content"]),
            stop_reason=raw.get("stop_reason") or "unknown",
            input_tokens=sum(
                u.get(k) or 0
                for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
            ),
            output_tokens=u.get("output_tokens") or 0,
            model=raw.get("model") or self.info.model,
        )


NO_CREDENTIALS = (
    "No usable Anthropic credentials. Run `ant auth login`, or set ANTHROPIC_API_KEY, "
    "then restart Axiom."
)


# --- deterministic stub ---------------------------------------------------------------------
@dataclass
class StubProvider:
    """Not an AI model: fixed rules that exercise the provider contract in tests. It sends
    nothing anywhere. The final answer deliberately contains an invented number so tests can
    prove that Axiom withholds it."""

    info: ProviderInfo = field(
        default_factory=lambda: ProviderInfo(
            "stub", "Test stub (not an AI model)", "stub-1", False, "this computer", (0.0, 0.0)
        )
    )

    def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        timeout_s: float,
    ) -> ProviderTurn:
        step = sum(1 for m in messages if m["role"] == "assistant")
        last = messages[-1]["content"]
        results = [json.loads(b["content"]) for b in last if b["type"] == "tool_result"]
        text = " ".join(b["text"] for b in last if b["type"] == "text")
        content = self._next(step, results[0] if results else None, text)
        size = len(json.dumps(messages, default=str)) // 4
        reason = "tool_use" if content[-1]["type"] == "tool_use" else "end_turn"
        return ProviderTurn(content, reason, size, 20, self.info.model)

    def _next(self, step: int, result: Any, text: str) -> list[Block]:
        def call(name: str, **args: Any) -> list[Block]:
            return [{"type": "tool_use", "id": f"stub_{step}", "name": name, "input": args}]

        def say(message: str) -> list[Block]:
            return [{"type": "text", "text": message}]

        if result is None:
            if '"claims"' in text:
                return say("The first shared value is [[C1]]. An invented value is 0.9173.")
            return call("list_results" if "summar" in text.lower() else "list_datasets")
        if result.get("datasets"):
            return call(
                "inspect_schema",
                dataset_version_id=result["datasets"][0]["dataset_version_id"],
            )
        if "columns" in result:
            numeric = [
                c["name"]
                for c in result["columns"]
                if c["type"] in ("integer", "decimal", "float") and not c["name"].endswith("_id")
            ]
            return call(
                "request_analysis_run",
                dataset_version_id=result["dataset_version_id"],
                method_id="desc.summary",
                config={"variables": [{"column": numeric[0]}]},
            )
        if result.get("results"):
            r = result["results"][0]
            return call("get_result", kind=r["kind"], result_id=r["result_id"])
        if "claims" in result:
            return say("The first shared value is [[C1]]. An invented value is 0.9173.")
        if result.get("status") == "awaiting_user_approval":
            return say("I have prepared a request. Please review and approve it.")
        return say("There is nothing to do yet.")


def make_provider(settings: Settings) -> Provider | None:
    """The configured provider, or None when the copilot is off (the default)."""
    if settings.ai_provider == "anthropic":
        return AnthropicProvider(
            settings.ai_model or ANTHROPIC_DEFAULT_MODEL,
            effort=settings.ai_effort,
            fallbacks=settings.ai_fallbacks,
        )
    if settings.ai_provider == "stub":
        return StubProvider()
    return None


def _key_file_set() -> bool:
    import os  # noqa: PLC0415

    return bool(os.environ.get("ANTHROPIC_API_KEY_FILE"))
