"""The only module that calls the Anthropic API."""

from __future__ import annotations

import os

import anthropic
from anthropic import transform_schema
from pydantic import BaseModel, ValidationError

from tools.schemas import LLMAPIError, LLMBadOutput, LLMRefusal, LLMResult, LLMTruncated

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "high"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 32_000  # also has to cover the model's thinking

# USD per million tokens: input, output, cache write (5 minute), cache read.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 5.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 2.50, 0.10),
}

NO_CREDENTIALS = (
    "No usable Claude credentials. Sign in with `ant auth login`, "
    "or add ANTHROPIC_API_KEY to the .env file."
)


def estimate_cost(model: str, usage: dict) -> float | None:
    if model not in PRICES:
        return None
    input_price, output_price, write_price, read_price = PRICES[model]
    return round(
        (
            usage["input_tokens"] * input_price
            + usage["output_tokens"] * output_price
            + usage["cache_creation_input_tokens"] * write_price
            + usage["cache_read_input_tokens"] * read_price
        )
        / 1_000_000,
        6,
    )


def _api_error(exc: Exception) -> LLMAPIError:
    """Map SDK errors, most specific first. The SDK has already retried what it can."""
    if isinstance(exc, anthropic.AuthenticationError):
        return LLMAPIError(f"Authentication failed. {NO_CREDENTIALS}")
    if isinstance(exc, anthropic.PermissionDeniedError):
        return LLMAPIError(f"These credentials are not allowed to do this: {exc.message}")
    if isinstance(exc, anthropic.NotFoundError):
        return LLMAPIError(f"Model or endpoint not found: {exc.message}")
    if isinstance(exc, anthropic.RateLimitError):
        return LLMAPIError("Rate limited, and the SDK's retries did not clear it. Try again later.")
    if isinstance(exc, anthropic.APIStatusError):
        return LLMAPIError(f"API error {exc.status_code}: {exc.message}")
    if isinstance(exc, anthropic.APIConnectionError):
        return LLMAPIError("Could not reach the API. Check the network connection.")
    return LLMAPIError(f"Claude SDK error: {exc}")


class ClaudeBackend:
    name = "claude"

    def __init__(
        self,
        model: str | None = None,
        effort: str | None = None,
        fallbacks: str | None = None,
        client: anthropic.Anthropic | None = None,
    ):
        self.model = model or os.getenv("LLM_MODEL") or DEFAULT_MODEL
        self.effort = effort or os.getenv("LLM_EFFORT") or DEFAULT_EFFORT
        self.fallbacks = fallbacks or os.getenv("LLM_FALLBACKS") or "default"
        self._client = client

    @property
    def client(self) -> anthropic.Anthropic:
        if self._client is None:
            try:
                self._client = anthropic.Anthropic()
            except anthropic.AnthropicError as exc:
                raise LLMAPIError(f"{NO_CREDENTIALS} ({exc})") from exc
        return self._client

    def check(self) -> str:
        """Confirm credentials and model access. Generates nothing and costs nothing."""
        try:
            info = self.client.models.retrieve(self.model)
        except anthropic.AnthropicError as exc:
            raise _api_error(exc) from exc
        except TypeError as exc:
            if "authentication" not in str(exc).lower():
                raise
            raise LLMAPIError(NO_CREDENTIALS) from exc
        return f"Credentials work. Model: {info.display_name} ({info.id}), effort: {self.effort}."

    def request_arguments(
        self, schema: type[BaseModel], system: str, source_block: str, instructions: str
    ) -> dict:
        arguments = {
            "model": self.model,
            "max_tokens": MAX_TOKENS,
            "system": system,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        # Shared prefix first and cached; the part that varies comes after it.
                        {"type": "text", "text": source_block, "cache_control": {"type": "ephemeral"}},
                        {"type": "text", "text": instructions},
                    ],
                }
            ],
            # The schema goes in as raw JSON and is parsed after the stream ends. The SDK's
            # parsing helper raises mid-stream on a cut-off reply, losing stop reason and usage.
            "output_config": {
                "effort": self.effort,
                "format": {"type": "json_schema", "schema": transform_schema(schema)},
            },
        }
        if self.fallbacks != "off":
            arguments["betas"] = [FALLBACK_BETA]
            arguments["fallbacks"] = "default"
        return arguments

    def generate(
        self,
        task: str,
        schema: type[BaseModel],
        system: str,
        source_block: str,
        instructions: str,
        payload: dict,
    ) -> LLMResult:
        arguments = self.request_arguments(schema, system, source_block, instructions)
        try:
            with self.client.beta.messages.stream(**arguments) as stream:
                message = stream.get_final_message()
                request_id = stream.response.headers.get("request-id")
        except anthropic.AnthropicError as exc:
            raise _api_error(exc) from exc
        except TypeError as exc:
            if "authentication" not in str(exc).lower():
                raise
            raise LLMAPIError(NO_CREDENTIALS) from exc

        meta = self._meta(task, message, request_id)
        if message.stop_reason == "refusal":
            category = getattr(getattr(message, "stop_details", None), "category", None)
            raise LLMRefusal(f"The model declined this request (category: {category or 'not given'}).", meta)
        if message.stop_reason == "max_tokens":
            raise LLMTruncated(f"The reply hit the {MAX_TOKENS:,} token limit and is incomplete.", meta)
        text = "".join(block.text for block in message.content if block.type == "text")
        try:
            parsed = schema.model_validate_json(text)
        except ValidationError as exc:
            raise LLMBadOutput(
                f"The reply did not match the expected format (stop reason: {message.stop_reason}, "
                f"{exc.error_count()} validation errors).",
                meta,
            ) from exc
        return LLMResult(parsed.model_dump(), meta)

    def _meta(self, task: str, message, request_id: str | None) -> dict:
        usage = {
            key: getattr(message.usage, key, 0) or 0
            for key in (
                "input_tokens",
                "output_tokens",
                "cache_creation_input_tokens",
                "cache_read_input_tokens",
            )
        }
        served = message.model  # differs from the request if a fallback served it
        return {
            "backend": self.name,
            "task": task,
            "requested_model": self.model,
            "served_model": served,
            "effort": self.effort,
            "request_id": request_id,
            "stop_reason": message.stop_reason,
            "usage": usage,
            "cost_usd": estimate_cost(served, usage),
        }
