"""The Anthropic model the extraction agents run on."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Final, Literal

import pydantic_ai
from anthropic import AsyncAnthropic
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models.anthropic import AnthropicModel, AnthropicModelSettings
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.providers.anthropic import AnthropicProvider

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pydantic_ai.messages import ModelMessage
    from pydantic_ai.models import ModelRequestParameters
    from pydantic_ai.settings import ModelSettings

# pydantic-ai prints a first-run banner to the console. It carries no
# payload, but it is noise in a service's container logs.
pydantic_ai.BANNER_ENABLED = False

DEFAULT_MODEL = "claude-haiku-5-5"

# Haiku 5.5 thinks adaptively, and effort sets how much. Its default is
# medium, and production has run extraction at that default, so pinning
# medium keeps today's quality while a provider default can't move it.
# Going lower should wait until it is measured on real receipts.
EXTRACTION_EFFORT: Final[Literal["medium"]] = "medium"

# A deadline on each model request, below `item_timeout_seconds`, so a hung
# call raises ModelRequestTimeout (transient) instead of holding the item.
LLM_REQUEST_TIMEOUT_SECONDS: Final = 180.0


def anthropic_model(
    *, api_key: str, model: str
) -> tuple[AnthropicModel, AnthropicModelSettings]:
    """The model, using ``api_key``, and the settings to run it with.

    The key goes to the provider, so ``ANTHROPIC_API_KEY`` isn't consulted.
    The effort is set only on models that take one: an older model rejects it.
    No sampling parameters are set; Haiku 5.5 rejects non-default ones.
    """
    # The SDK traces every request with OpenTelemetry by default, following
    # the global tracer provider and ANTHROPIC_OPEN_TELEMETRY_* variables; a
    # span can carry the request (a statement's text) and the reply. Off,
    # whatever the environment says, and no trace headers sent either.
    client = AsyncAnthropic(
        api_key=api_key, open_telemetry={"traces": False, "propagation": False}
    )
    llm = AnthropicModel(model, provider=AnthropicProvider(anthropic_client=client))
    settings = AnthropicModelSettings(request_timeout=LLM_REQUEST_TIMEOUT_SECONDS)
    if llm.profile.get("anthropic_supports_effort", False):
        settings["anthropic_effort"] = EXTRACTION_EFFORT
    return llm, settings


def with_ceiling(
    settings: ModelSettings | None, ceiling: int, timeout: float | None = None
) -> ModelSettings:
    merged: ModelSettings = {**(settings or {}), "max_tokens": ceiling}
    if timeout is not None:
        merged["request_timeout"] = timeout
    return merged


class OutputCeilingReachedError(Exception):
    """The model stopped at the output ceiling; the response is incomplete.

    ``response`` holds the model's cut-off output, which can carry statement
    or receipt text: never log it.
    """

    def __init__(self, response: ModelResponse) -> None:
        super().__init__("the model stopped at its output token ceiling")
        self.response = response


class ContextWindowExceededError(Exception):
    """The model stopped because input and output filled its context window.

    pydantic-ai reports this stop as ``length``, like the output ceiling,
    but it isn't a long account, so it is never read as ``too_many_lines``
    or a capped first pass. U1's token cap keeps every input far inside the
    window, so this means a bug or a changed model; it propagates as an
    item error. ``response`` is never logged.
    """

    def __init__(self, response: ModelResponse) -> None:
        super().__init__("the model stopped at its context window")
        self.response = response


# The provider's own stop reason, where pydantic-ai keeps it. This value is
# Anthropic's: another provider's context-window stop has its own raw reason
# (or none), so on another provider it falls through to a cap, as
# too_many_lines or a capped first pass, until its reason is added here.
_CONTEXT_WINDOW_STOPS: Final = frozenset({"model_context_window_exceeded"})


# pre-commit's mypy runs without pydantic-ai installed, where the base is Any.
class StopAtCeiling(WrapperModel):  # type: ignore[misc,unused-ignore]
    """A model that raises as soon as a response stops at the output ceiling.

    pydantic-ai would otherwise answer a cut-off tool call with an output
    retry, which would stop in the same place and cost a second call.
    """

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        response = await super().request(
            messages, model_settings, model_request_parameters
        )
        if response.finish_reason == "length":
            raw = (response.provider_details or {}).get("finish_reason")
            if raw in _CONTEXT_WINDOW_STOPS:
                raise ContextWindowExceededError(response)
            raise OutputCeilingReachedError(response)
        return response


def was_retried(messages: Sequence[Any]) -> bool:
    """Whether a response came before the one that stopped at the ceiling.

    Only a cut-off first response is a cap. One that follows an output
    retry began as a schema error, which stays an item error, retried by
    the pipeline, rather than a cap that would hold or reject for good.
    """
    return any(isinstance(m, ModelResponse) for m in messages)


# Loggers that print a whole request or response at DEBUG: the anthropic
# SDK logs each request's options, which hold the document text (a
# statement's account numbers) and, on a retry, the model's earlier output;
# the HTTP stack under it (httpx, httpcore, and their 2.x forks httpx2 and
# httpcore2) logs connection and stream events. Every top-level logger whose
# name starts with one of these prefixes is clamped, so a renamed or forked
# package is caught too; the known names are clamped even before import.
PAYLOAD_LOGGER_PREFIXES: Final = ("anthropic", "httpx", "httpcore")
PAYLOAD_LOGGERS: Final = ("anthropic", "httpx", "httpx2", "httpcore", "httpcore2")


def _payload_logger_names() -> set[str]:
    """The known names, and every logger already made under the prefixes.

    Children are included: a child given its own level (say
    ``anthropic._base_client`` set to DEBUG by hand) would otherwise log
    below its clamped parent.
    """
    registry = logging.root.manager.loggerDict
    under = [n for n in registry if n.split(".")[0].startswith(PAYLOAD_LOGGER_PREFIXES)]
    # Every top-level name, even one only a placeholder for its children so
    # far, and every child that is a real logger (it may have its own level).
    tops = {n.split(".")[0] for n in under}
    made = {n for n in under if isinstance(registry[n], logging.Logger)}
    return set(PAYLOAD_LOGGERS) | tops | made


def quiet_payload_loggers() -> None:
    """Hold the payload loggers at INFO or above, whatever the app's level.

    Called when logging is configured, whenever an agent is built (by
    which time the HTTP stack is imported) and at the start of every
    statement run, so neither the app's DEBUG level nor
    ``ANTHROPIC_LOG=debug`` can print a request. Every top-level logger
    under the prefixes is clamped, which covers its children; a child that
    was given its own level below INFO is clamped too (a decision:
    statements carry account numbers). A level set by hand between two
    calls holds until the next one: code that lowers a payload logger
    during a statement run is clamped at the next run, not at once. So
    nothing in this process may set one below INFO.
    """
    for name in _payload_logger_names():
        logger = logging.getLogger(name)
        top = "." not in name
        if (top and logger.level < logging.INFO) or (
            not top and logging.NOTSET < logger.level < logging.INFO
        ):
            logger.setLevel(logging.INFO)
