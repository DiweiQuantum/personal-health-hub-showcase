"""Model fallback for the AI coach: when the provider fails on one model, try the next one.

Chain = config["model"] followed by config["fallback_models"] (a list; [] turns fallback off); without that key
the built-in list for the configured model is used. A run stays on the model that last answered, so the tool
rounds of one conversation do not jump back to a failing model.

Retried: unreachable / broken connection, unreadable or empty reply, HTTP 400, 404, 408, 429 and 5xx.
Not retried: 401, 402, 403 (key, balance or permission: another model will not help) and a user's cancel.
Only model names and short error codes are logged.
"""
from __future__ import annotations

import http.client
import logging
from typing import Any, Callable

log = logging.getLogger("phh.coach.model")

DEFAULT_FALLBACKS = {"gpt-6.2-sol": ("gpt-6.1-terra", "gpt-6.1-sol")}
RETRY_STATUS = (400, 404, 408, 429)


def model_chain(config: dict[str, Any]) -> list[str]:
    first = str(config["model"])
    extra = config.get("fallback_models")
    if not isinstance(extra, list):
        extra = DEFAULT_FALLBACKS.get(first, ())
    return list(dict.fromkeys([first, *(m for m in extra if isinstance(m, str) and m.strip())]))


def retryable(code: str) -> bool:
    if code.startswith("provider_http_"):
        status = code.rsplit("_", 1)[-1]
        return status.isdigit() and (int(status) in RETRY_STATUS or int(status) >= 500)
    return code.startswith(("provider_unreachable", "provider_bad_response", "provider_response_too_large",
                            "provider_empty_reply"))


def _empty(reply: dict[str, Any]) -> bool:
    return not str(reply.get("content") or "").strip() and not reply.get("tool_calls")


class ModelFallback:
    """Wraps a chat function: same call signature, tries the chain until one model answers."""

    def __init__(self, chat: Callable[..., dict[str, Any]], config: dict[str, Any],
                 on_switch: Callable[[], None] | None = None):
        self.chat, self.chain, self.on_switch = chat, model_chain(config), on_switch
        self.index = 0
        self.failures: list[tuple[str, str]] = []

    def __call__(self, config: dict[str, Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
        for index in range(self.index, len(self.chain)):
            model, last = self.chain[index], index == len(self.chain) - 1
            try:
                try:
                    reply = self.chat({**config, "model": model}, *args, **kwargs)
                except (OSError, http.client.HTTPException) as exc:        # connection dropped while reading
                    raise RuntimeError(f"provider_unreachable:{type(exc).__name__}") from None
                if _empty(reply) and not last:
                    raise RuntimeError("provider_empty_reply")
            except RuntimeError as exc:
                code = str(exc)[:80]
                self.failures.append((model, code))
                if last or not retryable(code):
                    raise
                log.warning("model %s failed (%s); trying %s", model, code, self.chain[index + 1])
                if self.on_switch:
                    self.on_switch()
                continue
            self.index = index
            return reply
        raise RuntimeError("provider_no_model")                            # unreachable: the chain is never empty
