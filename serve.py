# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Modified for Dekpan Harness by reformatting the upstream entrypoint.
"""Hermes agent harness that runs one `hermes chat` process per task.

The `task_env` plugin runs Hermes terminal commands in the task container, and
Hermes file tools operate through that terminal. The task's MCP servers are
reached through the local relay.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hmac
import http.client
import json
import os
import pathlib
import re
import secrets
import shutil
import signal
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, NamedTuple, Self
from urllib.parse import urlsplit, urlunsplit

import harness
import taskbridge

HERE = pathlib.Path(__file__).resolve().parent
HERMES = "/opt/harness/venv/bin/hermes"
# hermes's own default turn cap: the task's time limit is what ends a run
MAX_TURNS = 500
# hermes is told to wrap up this long before the limit: at max effort one model
# call can take minutes
BUDGET_MARGIN_SEC = 600
# task-container requests allowed in flight at once: leaves two of the
# evaluator's eight slots free for a direct cancel and done exchange
TASK_IO_LIMIT = 6
TASK_IO_KINDS = frozenset({"exec", "read_file", "write_file", "http"})
# seconds Hermes's process group gets to exit after SIGTERM before SIGKILL
KILL_GRACE_SEC = 5
# seconds allowed to drain Hermes's output pipes after stopping the group
PUMP_GRACE_SEC = 5
# Claude models come with an Anthropic endpoint (ANTHROPIC_BASE_URL) and use
# hermes's Anthropic provider. Any other model uses an OpenAI-compatible
# provider on MODEL_BASE_URL, defined in config.yaml under this name.
OPENAI_PROVIDER = "task-model"
OPENAI_KEY_ENV = "TASK_MODEL_API_KEY"
# thinking_patch.py makes hermes send Claude's earlier signed thinking back to
# the endpoint this variable names (otherwise hermes strips it for any endpoint
# but Anthropic's own)
NATIVE_THINKING_ENV = "HERMES_NATIVE_THINKING_BASE_URL"
# request timeout of hermes's side calls (the compressor's summary, image
# descriptions), and how long the summary may stream nothing: at max effort it
# can think for minutes before its first token
AUX_TIMEOUT_SEC = 1800
# Request timeout and stream-idle timeout for model calls, raised from hermes's
# defaults (1800 s and 90 to 180 s) so a max-effort reply that thinks silently
# for minutes is not cut off. They are set both in the provider config and in
# the environment, which some hermes code paths read instead.
REQUEST_TIMEOUT_SEC = 3600
STREAM_IDLE_SEC = 1800
TIMEOUTS = {
    "request_timeout_seconds": REQUEST_TIMEOUT_SEC,
    "stale_timeout_seconds": STREAM_IDLE_SEC,
}
TIMEOUT_ENV = {
    "HERMES_API_TIMEOUT": str(REQUEST_TIMEOUT_SEC),
    "HERMES_STREAM_STALE_TIMEOUT": str(STREAM_IDLE_SEC),
    "HERMES_API_CALL_STALE_TIMEOUT": str(STREAM_IDLE_SEC),
    "HERMES_STREAM_READ_TIMEOUT": str(STREAM_IDLE_SEC),
}
# Retry waits after an interrupted or transiently failed attempt; at most four
# total attempts per call, including the first.
RETRY_DELAYS = (2, 6, 18)
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1
RETRYABLE_STATUS = frozenset({408, 429})
# Claude's context window, which the compressor's summary call is told
CLAUDE_CONTEXT = 1_000_000
# Neon's context window and output limit
NEON_MODELS = ("gemini-4-neon", "google-cloud/gemini-4-neon")
NEON_CONTEXT = 512_000
NEON_MAX_OUTPUT = 32_768
# turns a delegated subagent may take (hermes's default is 250)
DELEGATE_MAX_ITERATIONS = 50
# Profiles select the reasoning effort for main, compression and delegated calls
PROFILES = ("MEMO", "DESIGN", "HYBRID")
PROFILE_ENV = "TASK_PROFILE"
MEMO_EFFORT_ENV = "MEMO_REASONING_EFFORT"
DESIGN_EFFORT_ENV = "DESIGN_REASONING_EFFORT"
# Request ceiling on the loopback relay
MAX_MODEL_BODY = 32 << 20
# Global token brakes on the session ledger: exploration stops at the soft cap
# and every new call is rejected at the hard cap
EXPLORATION_TOKEN_CAP = 55_000_000
HARD_TOKEN_CAP = 88_000_000
# Conservative reservation for one attempt: prompt bytes per token and the
# output budget assumed when the request names none
CHARS_PER_TOKEN = 4
DEFAULT_OUTPUT_RESERVE = 32_768
# Longest wait for delivering reported usage to the session before replying
USAGE_DELIVERY_TIMEOUT_SEC = 30
# Fields that must never reach an upstream model endpoint
NON_ANTHROPIC_STRIP = (
    "thinkingBudget",
    "cache_control",
    "web_search_options",
    "google_search",
    "code_execution",
    "reasoning",
    "thinking",
    "thinking_budget",
    "reasoningEffort",
    "budget_tokens",
    "reasoning_effort",
)
ANTHROPIC_WIRE_STRIP = (
    "thinkingBudget",
    "web_search_options",
    "google_search",
    "code_execution",
    "temperature",
    "top_p",
    "top_k",
    "budget_tokens",
)
ANTHROPIC_STRIP = ("temperature", "top_p", "top_k", "budget_tokens")
# Upstream credentials and endpoints stay in serve.py, never in Hermes's env
SENSITIVE_ENV_PREFIXES = (
    "OPENAI_",
    "MODEL_",
    "ANTHROPIC_",
    "GOOGLE_",
    "GEMINI_",
)
# Toolsets switched off: they need the internet, a display or a person, keep
# state between runs, or are not needed for one task in a container.
DISABLED_TOOLSETS = [
    "web",
    "search",
    "x_search",
    "browser",
    "vision",
    "video",
    "image_gen",
    "video_gen",
    "tts",
    "memory",
    "session_search",
    "cronjob",
    "clarify",
    "code_execution",
    "computer_use",
    "kanban",
    "connections",
]


def disabled_toolsets() -> list[str]:
    """Returns the toolsets disabled for this run.

    Vision stays disabled unless `ENABLE_VISION=1` explicitly opts in.

    Returns:
      The toolset names passed to Hermes `agent.disabled_toolsets`.
    """
    if os.environ.get("ENABLE_VISION") == "1":
        return [name for name in DISABLED_TOOLSETS if name != "vision"]
    return list(DISABLED_TOOLSETS)


def normalize_profile(profile: str | None = None) -> str:
    """Returns a known task profile in upper case.

    Args:
      profile: Profile name; defaults to `TASK_PROFILE` or `MEMO`.

    Returns:
      One of `MEMO`, `DESIGN` or `HYBRID`.

    Raises:
      ValueError: If the profile is not one of the known profiles.
    """
    value = str(profile or os.environ.get(PROFILE_ENV, "MEMO")).strip().upper()
    if value not in PROFILES:
        raise ValueError(f"Unknown profile: {profile!r}")
    return value


def task_profile(instruction: str) -> str:
    """Returns the task profile for an instruction.

    An explicit `TASK_PROFILE` override wins; otherwise the profile is
    classified from the instruction text alone, never from task names or IDs.

    Args:
      instruction: Original task instruction text.

    Returns:
      `MEMO`, `DESIGN` or `HYBRID`.
    """
    override = os.environ.get(PROFILE_ENV, "").strip()
    if override:
        return normalize_profile(override)
    return harness.classify_instruction(instruction)


def reasoning_effort(profile: str | None = None) -> str:
    """Returns the reasoning level hermes asks the task's model for.

    MEMO uses `MEMO_REASONING_EFFORT` (default `medium`); DESIGN and HYBRID use
    `DESIGN_REASONING_EFFORT` (default `high`).

    Args:
      profile: Task profile; defaults to `TASK_PROFILE` or `MEMO`.

    Returns:
      The reasoning effort string for the profile.
    """
    if normalize_profile(profile) == "MEMO":
        return os.environ.get(MEMO_EFFORT_ENV) or "medium"
    return os.environ.get(DESIGN_EFFORT_ENV) or "high"


def provider_kind(model: str | None = None) -> str:
    """Selects the provider policy from MODEL_NAME and the environment.

    Args:
      model: Model name; defaults to `MODEL_NAME`.

    Returns:
      `neon`, `anthropic` or `custom`.
    """
    name = (model or os.environ.get("MODEL_NAME", "")).lower()
    if os.environ.get("ANTHROPIC_BASE_URL") or "claude" in name:
        return "anthropic"
    if name in NEON_MODELS:
        return "neon"
    return "custom"


def _env_int(name: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return None


def context_length(kind: str | None = None) -> int | None:
    """Returns the context window for the provider policy.

    Args:
      kind: Provider kind; defaults to `provider_kind()`.

    Returns:
      Context length in tokens, or `None` when unknown.
    """
    kind = kind or provider_kind()
    if kind == "neon":
        return NEON_CONTEXT
    if kind == "anthropic":
        return CLAUDE_CONTEXT
    return _env_int("MODEL_CONTEXT_LENGTH")


def max_output_tokens(kind: str | None = None) -> int | None:
    """Returns the output token limit for the provider policy.

    Args:
      kind: Provider kind; defaults to `provider_kind()`.

    Returns:
      Output token limit, or `None` when the provider leaves it unset.
    """
    kind = kind or provider_kind()
    if kind == "neon":
        return NEON_MAX_OUTPUT
    if kind == "custom":
        return _env_int("MODEL_MAX_TOKENS")
    return None


def _top_fields(payload: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if key not in names}


def _clean_blocks(blocks: Any, names: tuple[str, ...]) -> Any:
    """Strips control keys from request blocks, never from tool data."""
    if not isinstance(blocks, list):
        return blocks
    cleaned = []
    for block in blocks:
        if not isinstance(block, dict):
            cleaned.append(block)
            continue
        item = {key: value for key, value in block.items() if key not in names}
        if block.get("type") != "tool_use" and isinstance(item.get("content"), list):
            item["content"] = _clean_blocks(item["content"], names)
        cleaned.append(item)
    return cleaned


def _clean_messages(messages: Any, names: tuple[str, ...]) -> Any:
    if not isinstance(messages, list):
        return messages
    cleaned = []
    for message in messages:
        if not isinstance(message, dict):
            cleaned.append(message)
            continue
        item = {key: value for key, value in message.items() if key not in names}
        if isinstance(item.get("content"), list):
            item["content"] = _clean_blocks(item["content"], names)
        cleaned.append(item)
    return cleaned


def _local_tools(
    tools: Any,
    names: tuple[str, ...],
    *,
    anthropic: bool = False,
) -> list[dict[str, Any]]:
    kept = []
    for tool in tools if isinstance(tools, list) else []:
        if not isinstance(tool, dict):
            continue
        if anthropic:
            if (
                tool.get("type") in (None, "custom")
                and isinstance(tool.get("name"), str)
                and isinstance(tool.get("input_schema"), dict)
            ):
                kept.append({k: v for k, v in tool.items() if k not in names})
        elif (
            tool.get("type") == "function"
            and isinstance(tool.get("function"), dict)
            and isinstance(tool["function"].get("name"), str)
        ):
            item = {k: v for k, v in tool.items() if k not in names}
            item["function"] = {
                k: v for k, v in tool["function"].items() if k not in names
            }
            kept.append(item)
    return kept


def _drop_required_tool_choice(payload: dict[str, Any]) -> None:
    choice = payload.get("tool_choice")
    if choice is None:
        return
    if isinstance(choice, str) and choice in ("auto", "none"):
        return
    if isinstance(choice, dict) and choice.get("type") == "auto":
        return
    payload.pop("tool_choice", None)


def _mark_blocks(blocks: Any, marker: dict[str, str]) -> Any:
    if isinstance(blocks, str) and blocks:
        return [{"type": "text", "text": blocks, "cache_control": dict(marker)}]
    if (
        isinstance(blocks, list)
        and blocks
        and isinstance(blocks[-1], dict)
        and not any(isinstance(b, dict) and "cache_control" in b for b in blocks)
    ):
        marked = dict(blocks[-1])
        marked["cache_control"] = dict(marker)
        return [*blocks[:-1], marked]
    return blocks


def _mark_anthropic_cache(payload: dict[str, Any]) -> dict[str, Any]:
    marker = {"type": "ephemeral"}
    if "system" in payload:
        payload["system"] = _mark_blocks(payload["system"], marker)
    messages = payload.get("messages")
    if isinstance(messages, list) and messages and isinstance(messages[-1], dict):
        last = dict(messages[-1])
        if isinstance(last.get("content"), (str, list)):
            last["content"] = _mark_blocks(last["content"], marker)
            messages[-1] = last
    return payload


def _mark_openai_cache(payload: dict[str, Any]) -> dict[str, Any]:
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return payload
    marker = {"type": "ephemeral"}
    for index in {0, len(messages) - 1}:
        message = messages[index]
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str) and content:
            message["content"] = [
                {
                    "type": "text",
                    "text": content,
                    "cache_control": dict(marker),
                }
            ]
        elif isinstance(content, list) and content and isinstance(content[-1], dict):
            marked = dict(content[-1])
            marked["cache_control"] = dict(marker)
            message["content"] = [*content[:-1], marked]
        elif isinstance(content, dict):
            marked = dict(content)
            marked["cache_control"] = dict(marker)
            message["content"] = marked
    return payload


def _endpoint(base: str, suffix: str) -> str | None:
    try:
        parts = urlsplit(base)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    path = parts.path.rstrip("/") + suffix
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


class Usage(NamedTuple):
    """Tokens one attempt reported; cached prompt tokens are already counted."""

    input_tokens: int
    output_tokens: int
    cache_read_tokens: int


def _int_field(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _openai_usage(usage: Any) -> Usage | None:
    """Reads an OpenAI usage object; cached and reasoning tokens are subsets."""
    if not isinstance(usage, dict):
        return None
    prompt = _int_field(usage.get("prompt_tokens", usage.get("input_tokens")))
    completion = _int_field(usage.get("completion_tokens", usage.get("output_tokens")))
    if prompt + completion <= 0:
        return None
    details = usage.get("prompt_tokens_details")
    cached = (
        _int_field(details.get("cached_tokens")) if isinstance(details, dict) else 0
    )
    return Usage(prompt, completion, cached)


def _anthropic_usage(usage: Any) -> Usage | None:
    """Reads an Anthropic usage object, which lists cache tokens separately."""
    if not isinstance(usage, dict):
        return None
    read = _int_field(usage.get("cache_read_input_tokens"))
    created = _int_field(usage.get("cache_creation_input_tokens"))
    prompt = _int_field(usage.get("input_tokens")) + read + created
    output = _int_field(usage.get("output_tokens"))
    if prompt + output <= 0:
        return None
    return Usage(prompt, output, read)


def _usage_from_body(body: bytes, content_type: str, wire: str) -> Usage | None:
    """Extracts the usage an attempt reported, or `None` when it reported none."""
    parse = _anthropic_usage if wire == "anthropic" else _openai_usage
    raw: list[Any] = []
    if "text/event-stream" in content_type.lower():
        for line in body.splitlines():
            stripped = line.strip()
            if not stripped.startswith(b"data:"):
                continue
            data = stripped[5:].strip()
            if data == b"[DONE]":
                continue
            try:
                event = json.loads(data)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            raw.append(event.get("usage"))
            message = event.get("message")
            if isinstance(message, dict):
                raw.append(message.get("usage"))
    else:
        try:
            parsed = json.loads(body)
        except ValueError:
            return None
        if isinstance(parsed, dict):
            raw.append(parsed.get("usage"))
    best: Usage | None = None
    for item in raw:
        current = parse(item)
        if current is None:
            continue
        best = (
            current
            if best is None
            else Usage(*(max(a, b) for a, b in zip(best, current)))
        )
    return best


def _estimate(encoded: bytes, payload: dict[str, Any], limit: int | None) -> int:
    """Returns a conservative token reservation for one upstream attempt."""
    output = payload.get("max_completion_tokens", payload.get("max_tokens"))
    if not isinstance(output, int) or isinstance(output, bool) or output <= 0:
        output = limit or DEFAULT_OUTPUT_RESERVE
    return len(encoded) // CHARS_PER_TOKEN + 1 + output


class TokenLedger:
    """One session ledger shared by main, side, retry and repair calls.

    Spend is reserved before an upstream connection opens, so overlapping calls
    cannot oversubscribe a cap, and missing usage keeps the reservation as
    charged. Exploration stops at `EXPLORATION_TOKEN_CAP`; switching
    `exploration` off keeps the repair path open until `HARD_TOKEN_CAP` rejects
    every new call.
    """

    def __init__(self, session: Any = None):
        self.session = session
        self.exploration = True
        self.spent = 0
        self.reserved = 0
        self.reported = 0
        self._lock = threading.Lock()

    @property
    def total(self) -> int:
        with self._lock:
            return self.spent + self.reserved

    def reserve(self, estimate: int) -> str | None:
        """Reserves `estimate` tokens for one attempt.

        Returns:
          The cap that rejects the call (`"hard"` or `"exploration"`), or
          `None` when the attempt may open an upstream connection.
        """
        with self._lock:
            committed = self.spent + self.reserved
            if committed >= HARD_TOKEN_CAP:
                return "hard"
            if self.exploration and committed >= EXPLORATION_TOKEN_CAP:
                return "exploration"
            self.reserved += estimate
            return None

    def settle(self, reserved: int, usage: Usage | None) -> None:
        """Replaces a reservation with reported usage, or charges it when missing."""
        with self._lock:
            self.reserved -= reserved
            if usage is None:
                self.spent += reserved
                return
            self.spent += usage.input_tokens + usage.output_tokens
            self.reported += 1


class ModelRelay:
    """Loopback relay applying provider policy to main and auxiliary calls.

    Hermes receives this relay's URL and a per-session token; upstream keys and
    endpoints stay in this process. Both the OpenAI-compatible
    `/v1/chat/completions` route (Neon, custom and compression calls) and the
    Anthropic `/v1/messages` route (native Anthropic provider) are forwarded
    after sanitizing the payload for the selected provider policy. Each attempt
    reserves spend on the session `ledger`, and reported usage is delivered to
    the session as soon as the attempt completes.
    """

    def __init__(self, session: Any = None, profile: str | None = None):
        self.profile = normalize_profile(profile)
        self.model = os.environ["MODEL_NAME"]
        self.kind = provider_kind(self.model)
        self.token = secrets.token_hex(16)
        self.send_effort = os.environ.get("SEND_REASONING_EFFORT", "0") == "1"
        self.context_length = context_length(self.kind)
        self.max_output_tokens = max_output_tokens(self.kind)
        self.ledger = TokenLedger(session)
        self.url = ""
        self._server: _ModelServer | None = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def __enter__(self) -> Self:
        if self.ledger.session is not None:
            self._loop = asyncio.get_running_loop()
        self._server = _ModelServer(("127.0.0.1", 0), self)
        host, port = self._server.server_address[:2]
        self.url = f"http://{host}:{port}"
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def effort(self) -> str:
        return reasoning_effort(self.profile)

    def report(self, usage: Usage) -> None:
        """Delivers reported usage to the session before the reply is returned."""
        session, loop = self.ledger.session, self._loop
        if session is None or loop is None:
            return
        future = asyncio.run_coroutine_threadsafe(
            session.usage(
                self.model,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_tokens=usage.cache_read_tokens,
            ),
            loop,
        )
        with contextlib.suppress(Exception):
            future.result(timeout=USAGE_DELIVERY_TIMEOUT_SEC)

    def upstream(self, wire: str) -> tuple[str, str] | None:
        """Returns the upstream URL and key for a wire protocol, if configured."""
        if wire == "anthropic":
            base = os.environ.get("ANTHROPIC_BASE_URL", "").strip()
            if not base:
                return None
            key = os.environ.get("ANTHROPIC_API_KEY") or os.environ.get(
                "MODEL_API_KEY", ""
            )
            url = _endpoint(base, "/v1/messages")
            return (url, key) if url else None
        base = os.environ.get("MODEL_BASE_URL", "").strip()
        if not base:
            anthropic_base = os.environ.get("ANTHROPIC_BASE_URL", "").strip()
            base = anthropic_base.rstrip("/") + "/v1" if anthropic_base else ""
        if not base:
            return None
        key = os.environ.get("MODEL_API_KEY") or os.environ.get("ANTHROPIC_API_KEY", "")
        url = _endpoint(base, "/chat/completions")
        return (url, key) if url else None

    def sanitize(self, payload: dict[str, Any], wire: str) -> dict[str, Any]:
        """Applies the provider policy for `wire` to an upstream payload."""
        if wire == "anthropic":
            return self._anthropic_payload(payload)
        return self._openai_payload(payload)

    def _openai_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        out = _top_fields(payload, NON_ANTHROPIC_STRIP)
        if "messages" in out:
            out["messages"] = _clean_messages(out["messages"], NON_ANTHROPIC_STRIP)
        out["model"] = self.model
        if out.get("stream") is True:
            options = out.get("stream_options")
            out["stream_options"] = {
                **(options if isinstance(options, dict) else {}),
                "include_usage": True,
            }
        tools = _local_tools(out.get("tools"), NON_ANTHROPIC_STRIP)
        if tools:
            out["tools"] = tools
        else:
            out.pop("tools", None)
            out.pop("tool_choice", None)
            out.pop("parallel_tool_calls", None)
        if self.kind != "custom" or self.send_effort:
            out["reasoning_effort"] = self.effort()
        if self.kind == "anthropic":
            out = _top_fields(out, ANTHROPIC_STRIP)
            _drop_required_tool_choice(out)
            out = _mark_openai_cache(out)
        limit = self.max_output_tokens
        if limit is not None:
            current = out.get("max_completion_tokens", out.get("max_tokens"))
            value = (
                min(current, limit)
                if isinstance(current, int)
                and not isinstance(current, bool)
                and current > 0
                else limit
            )
            if "max_completion_tokens" in out:
                out["max_completion_tokens"] = value
            else:
                out["max_tokens"] = value
        return out

    def _anthropic_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        out = _top_fields(payload, ANTHROPIC_WIRE_STRIP)
        if "messages" in out:
            out["messages"] = _clean_messages(out["messages"], ANTHROPIC_WIRE_STRIP)
        out["model"] = self.model
        thinking = out.get("thinking")
        if isinstance(thinking, dict) and thinking.get("type") == "enabled":
            out.pop("thinking", None)
        tools = _local_tools(out.get("tools"), ANTHROPIC_WIRE_STRIP, anthropic=True)
        if tools:
            out["tools"] = tools
        else:
            out.pop("tools", None)
            out.pop("tool_choice", None)
        _drop_required_tool_choice(out)
        return _mark_anthropic_cache(out)


class _Incomplete(Exception):
    """An upstream attempt failed before a complete response was buffered."""


class _Rejected(Exception):
    """An upstream attempt returned a non-retryable failure."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _sse_finished(event: dict[str, Any]) -> bool:
    if event.get("type") == "message_stop":
        return True
    delta = event.get("delta")
    if (
        event.get("type") == "message_delta"
        and isinstance(delta, dict)
        and delta.get("stop_reason") is not None
    ):
        return True
    choices = event.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if isinstance(choice, dict) and choice.get("finish_reason") is not None:
                return True
    return False


def _stream_error(event: dict[str, Any]) -> tuple[int | None, str] | None:
    error = event.get("error")
    if error is None and event.get("type") == "error":
        error = event
    if error is None:
        return None
    if not isinstance(error, dict):
        return None, str(error)
    raw = error.get("code", error.get("status"))
    try:
        code = int(raw)
    except (TypeError, ValueError):
        code = None
    message = str(error.get("message") or "Model upstream stream error")
    return code, message


def _buffer_sse(response: http.client.HTTPResponse) -> bytes:
    buffer = bytearray()
    finished = False
    done = False
    while line := response.readline():
        buffer.extend(line)
        stripped = line.strip()
        if done:
            if not stripped:
                break
            continue
        if not stripped.startswith(b"data:"):
            continue
        data = stripped[5:].strip()
        if data == b"[DONE]":
            done = True
            continue
        try:
            event = json.loads(data)
        except ValueError as exc:
            raise _Incomplete() from exc
        if not isinstance(event, dict):
            continue
        error = _stream_error(event)
        if error is not None:
            code, message = error
            if code == 400 or (
                code is not None and 400 <= code < 500 and code not in RETRYABLE_STATUS
            ):
                raise _Rejected(code, message[:300])
            raise _Incomplete()
        if _sse_finished(event):
            finished = True
    if not finished:
        raise _Incomplete()
    return bytes(buffer)


class _ModelServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], relay: ModelRelay):
        self.relay = relay
        super().__init__(address, _ModelHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        print("Model relay request failed.", flush=True)


class _ModelHandler(BaseHTTPRequestHandler):
    server: _ModelServer
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        relay = self.server.relay
        path = urlsplit(self.path).path
        if path == "/v1/messages":
            if relay.kind != "anthropic":
                return self._error(404, "Unknown route")
            wire = "anthropic"
        elif path == "/v1/chat/completions":
            wire = "openai"
        else:
            return self._error(404, "Unknown route")
        if not self._authorized(relay.token):
            return self._error(401, "Invalid relay credentials")
        payload = self._json_body()
        if payload is None:
            return
        try:
            outgoing = relay.sanitize(payload, wire)
            encoded = json.dumps(outgoing, allow_nan=False).encode()
        except (ValueError, RecursionError):
            return self._error(400, "Invalid JSON")
        self._forward(relay, wire, encoded, outgoing)

    def _authorized(self, token: str) -> bool:
        expected = token.encode("ascii")
        auth = self.headers.get_all("Authorization", [])
        if len(auth) == 1:
            scheme, _, value = auth[0].partition(" ")
            if scheme.lower() == "bearer" and hmac.compare_digest(
                value.encode("latin-1"), expected
            ):
                return True
        keys = self.headers.get_all("x-api-key", [])
        return len(keys) == 1 and hmac.compare_digest(
            keys[0].encode("latin-1"), expected
        )

    def _json_body(self) -> dict[str, Any] | None:
        lengths = self.headers.get_all("Content-Length", [])
        if (
            "Transfer-Encoding" in self.headers
            or len(lengths) != 1
            or not re.fullmatch(r"[0-9]{1,10}", lengths[0])
        ):
            self._error(400, "Expected a Content-Length framed request")
            return None
        length = int(lengths[0])
        if length > MAX_MODEL_BODY:
            self._error(413, "Request too large")
            return None
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError
            payload = json.loads(body)
        except (ValueError, RecursionError):
            self._error(400, "Invalid JSON")
            return None
        if not isinstance(payload, dict):
            self._error(400, "Expected a JSON object")
            return None
        return payload

    def _error(self, status: int, message: str) -> None:
        body = json.dumps({"error": {"message": message}}).encode()
        self._send(status, "application/json", body)

    def _send(self, status: int, content_type: str | None, body: bytes) -> None:
        self.close_connection = True
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
            self.wfile.flush()
        except OSError:
            pass

    def _upstream_headers(self, wire: str, key: str) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if wire == "anthropic":
            headers["x-api-key"] = key
            headers["anthropic-version"] = (
                self.headers.get("anthropic-version") or "2023-06-01"
            )
            beta = self.headers.get_all("anthropic-beta", [])
            if len(beta) == 1:
                headers["anthropic-beta"] = beta[0]
        else:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _attempt(
        self,
        url: str,
        key: str,
        wire: str,
        encoded: bytes,
        timeout: float,
    ) -> tuple[int, str, bytes]:
        parts = urlsplit(url)
        connection = (
            http.client.HTTPSConnection
            if parts.scheme == "https"
            else http.client.HTTPConnection
        )
        upstream = connection(parts.hostname, parts.port, timeout=timeout)
        try:
            upstream.request(
                "POST", parts.path, encoded, self._upstream_headers(wire, key)
            )
            with upstream.getresponse() as response:
                status = response.status
                content_type = response.getheader("Content-Type") or ""
                if status != 200:
                    if status in RETRYABLE_STATUS or status >= 500:
                        raise _Incomplete()
                    try:
                        body = response.read()
                    except (http.client.HTTPException, OSError, ValueError):
                        body = b'{"error":{"message":"Model upstream rejected the request"}}'
                        content_type = "application/json"
                    return status, content_type, body
                if "text/event-stream" in content_type.lower():
                    return status, content_type, _buffer_sse(response)
                body = response.read()
                try:
                    json.loads(body)
                except ValueError as exc:
                    raise _Incomplete() from exc
                return status, content_type, body
        except (http.client.HTTPException, OSError, ValueError) as exc:
            raise _Incomplete() from exc
        finally:
            upstream.close()

    def _forward(
        self,
        relay: ModelRelay,
        wire: str,
        encoded: bytes,
        outgoing: dict[str, Any],
    ) -> None:
        target = relay.upstream(wire)
        if target is None:
            return self._error(502, "Model upstream is not configured")
        url, key = target
        deadline = time.monotonic() + REQUEST_TIMEOUT_SEC
        attempts = 0
        for attempt in range(MAX_ATTEMPTS):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            estimate = _estimate(encoded, outgoing, relay.max_output_tokens)
            blocked = relay.ledger.reserve(estimate)
            if blocked is not None:
                return self._error(403, f"Model {blocked} token cap reached")
            attempts += 1
            try:
                status, content_type, body = self._attempt(
                    url, key, wire, encoded, remaining
                )
            except _Rejected as rejected:
                relay.ledger.settle(estimate, None)
                return self._error(rejected.status, rejected.message)
            except _Incomplete:
                relay.ledger.settle(estimate, None)
            else:
                usage = _usage_from_body(body, content_type, wire)
                relay.ledger.settle(estimate, usage)
                if usage is not None:
                    relay.report(usage)
                return self._send(status, content_type, body)
            if attempt >= len(RETRY_DELAYS):
                break
            delay = RETRY_DELAYS[attempt]
            if time.monotonic() + delay >= deadline:
                break
            time.sleep(delay)
        self._error(502, f"Model upstream failed after {attempts} attempts")


def run_budget(left: float) -> int:
    """Computes the time budget in seconds passed to Hermes.

    Hermes emits a wrap-up notice at 80% of `--run-budget`. Dividing the desired
    wrap-up time by 0.8 triggers that notice `BUDGET_MARGIN_SEC` (or 40% of
    remaining time on short tasks) before the Hermes deadline.

    Args:
      left: Remaining Hermes time in seconds.

    Returns:
      The time budget in seconds (at least 1).
    """
    wrap_up = taskbridge.time_share(left, BUDGET_MARGIN_SEC, fraction=0.4)
    return max(1, int(wrap_up / 0.8))


@dataclasses.dataclass(frozen=True)
class Budget:
    """Time split for one Hermes run.

    Attributes:
      total: Total task seconds, or `None` for an untimed session.
      stop: Seconds reserved to stop Hermes and coordinate `done`.
      digest: Seconds reserved for the digest phase.
      gate: Seconds reserved for gate repair when enabled.
      deadline: Monotonic deadline for Hermes, or `None` when untimed.
    """

    total: float | None
    stop: int
    digest: int
    gate: int
    deadline: float | None


def gate_repair_enabled() -> bool:
    """Returns whether gate repair reserves part of the task budget."""
    return os.environ.get("ENABLE_GATE_REPAIR") == "1"


def plan_budget(total: float | None, start: float | None = None) -> Budget:
    """Splits total task seconds T into stop, digest, gate and deadline.

    Args:
      total: Total task seconds (`session.limits.agent_timeout_sec`), or
        `None` when the task is untimed.
      start: Monotonic start time; defaults to `time.monotonic()`.

    Returns:
      A `Budget` with `stop = min(90, max(15, int(.05*T)))`,
      `digest = min(180, int(.05*T))`,
      `gate = min(480, int(.15*T)) if ENABLE_GATE_REPAIR=1 else 0`, and
      `deadline = start + T - stop - gate`.
    """
    if total is None:
        return Budget(None, 0, 0, 0, None)
    total = max(0.0, float(total))
    stop = min(90, max(15, int(0.05 * total)))
    digest = min(180, int(0.05 * total))
    gate = min(480, int(0.15 * total)) if gate_repair_enabled() else 0
    started = time.monotonic() if start is None else start
    return Budget(total, stop, digest, gate, started + total - stop - gate)


def throttle_task_io(session: Any, limit: int = TASK_IO_LIMIT) -> None:
    """Caps in-flight exec, read_file, write_file and http requests.

    Other request kinds and the one-way `usage`, `log` and `done` messages
    bypass the semaphore so control messages never queue behind task I/O.

    Args:
      session: Session whose `request` method is wrapped, when present.
      limit: Maximum concurrent throttled requests.
    """
    request = getattr(session, "request", None)
    if not callable(request):
        return
    semaphore = asyncio.Semaphore(limit)

    async def guarded(kind: str, **fields: Any) -> dict[str, Any]:
        if kind not in TASK_IO_KINDS:
            return await request(kind, **fields)
        async with semaphore:
            return await request(kind, **fields)

    session.request = guarded


def model_provider(
    relay: ModelRelay,
) -> tuple[str, dict[str, Any], dict[str, str]]:
    """Returns the Hermes provider, its config entries, and its environment.

    Both the main provider and the compression summary route point at the
    loopback `relay`; Hermes only receives the relay's per-session token.

    Args:
      relay: The active loopback model relay.

    Returns:
      A tuple of `(provider_name, config_dict, env_dict)` for the task's model.
      `config_dict` names the model and the provider with its `TIMEOUTS`.
      `env_dict` holds the relay token under `OPENAI_KEY_ENV`; for Anthropic it
      also points `ANTHROPIC_BASE_URL` and `NATIVE_THINKING_ENV` at the relay.
    """
    name = os.environ["MODEL_NAME"]
    if relay.kind == "anthropic" and os.environ.get("ANTHROPIC_BASE_URL"):
        env = {
            OPENAI_KEY_ENV: relay.token,
            "ANTHROPIC_API_KEY": relay.token,
            "ANTHROPIC_BASE_URL": relay.url,
            NATIVE_THINKING_ENV: relay.url,
        }
        entry = {**TIMEOUTS}
        if relay.context_length is not None:
            entry["context_length"] = relay.context_length
        return (
            "anthropic",
            {"model": name, "providers": {"anthropic": entry}},
            env,
        )
    entry = {
        "base_url": relay.url + "/v1",
        "key_env": OPENAI_KEY_ENV,
        "api_mode": "chat_completions",
        **TIMEOUTS,
    }
    model = {"default": name, "provider": OPENAI_PROVIDER}
    if relay.context_length is not None:
        entry["context_length"] = relay.context_length
        model["context_length"] = relay.context_length
    return (
        OPENAI_PROVIDER,
        {"model": model, "providers": {OPENAI_PROVIDER: entry}},
        {OPENAI_KEY_ENV: relay.token},
    )


def summary_route(relay: ModelRelay) -> dict[str, Any]:
    """Builds the configuration for Hermes's context-compaction summary calls.

    The summary route uses the same loopback model relay and provider policy as
    the main provider, so auxiliary calls cannot bypass the relay.

    Args:
      relay: The active loopback model relay.

    Returns:
      The `auxiliary.compression` entry of `config.yaml`.
    """
    route: dict[str, Any] = {
        "provider": "custom",
        "model": os.environ["MODEL_NAME"],
        "base_url": relay.url + "/v1",
        "key_env": OPENAI_KEY_ENV,
        "api_mode": "chat_completions",
        "timeout": AUX_TIMEOUT_SEC,
        "no_progress_timeout": AUX_TIMEOUT_SEC,
    }
    if relay.context_length is not None:
        route["context_length"] = relay.context_length
    return route


def hermes_config(
    session: taskbridge.Session,
    relay: taskbridge.Relay,
    model: dict[str, Any],
    model_relay: ModelRelay,
) -> dict[str, Any]:
    """Builds the Hermes `config.yaml` dictionary for a task session.

    Args:
      session: The active task session.
      relay: The local HTTP relay for the task container.
      model: Model configuration entries from `model_provider`.
      model_relay: The loopback relay for model calls.

    Returns:
      The configuration dictionary to serialize as `config.yaml`.
    """
    return {
        **model,
        "toolsets": ["hermes-cli"],
        "agent": {
            "max_turns": MAX_TURNS,
            "disabled_toolsets": disabled_toolsets(),
            "reasoning_effort": model_relay.effort(),
        },
        "memory": {"memory_enabled": False, "user_profile_enabled": False},
        "compression": {"enabled": True, "threshold": 0.85},
        "terminal": {"backend": "task", "cwd": session.workdir, "timeout": 180},
        # Delegated children inherit this provider and its relay key.
        "delegation": {"max_iterations": DELEGATE_MAX_ITERATIONS},
        "checkpoints": {"enabled": False},
        "auxiliary": {
            "title_generation": {"enabled": False},
            "compression": summary_route(model_relay),
            "vision": {"timeout": AUX_TIMEOUT_SEC},
        },
        "curator": {"enabled": False},
        "security": {"allow_lazy_installs": False},
        "updates": {"check": False},
        "plugins": {"enabled": ["task_env"]},
        "mcp_servers": {
            s["name"]: {"url": relay.mcp_url(s["name"])} for s in session.mcp_servers
        },
    }


class Events:
    """Collects Hermes stream-json events and tracks the latest response text.

    The text emitted after the last tool call is stored as the session's final
    message so far, ensuring a cancelled task or an early exit still has an
    answer. The `result` event holds the final answer and token counts.
    """

    def __init__(self, session: taskbridge.Session):
        self.session, self.result, self.tail = session, {}, []

    async def on_line(self, line: bytes) -> None:
        """Processes one line of stream-json output from Hermes.

        Args:
          line: Raw line bytes read from the Hermes stdout stream.
        """
        try:
            event = json.loads(line)
        except ValueError:
            return
        kind = event.get("type") if isinstance(event, dict) else None
        if kind == "result":
            self.result = event
        elif kind in ("tool_use", "tool_result"):
            self.tail = []
        elif kind == "text" and isinstance(event.get("text"), str):
            self.tail.append(event["text"])
            self.session.final_message = (
                "".join(self.tail).strip() or self.session.final_message
            )

    @property
    def answer(self) -> str:
        """Returns the final answer text from the result event."""
        text = self.result.get("text")
        return text.strip() if isinstance(text, str) else ""


async def _shielded(coro: Any) -> Any:
    """Awaits `coro` even if the calling task is cancelled meanwhile."""
    task = asyncio.ensure_future(coro)
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return task.result()


async def _cleanup_process(
    proc: Any,
    pumps: list[asyncio.Task[Any]],
    wait_task: asyncio.Task[Any],
    cancel_task: asyncio.Task[Any] | None,
) -> None:
    """Stops Hermes's process group and drains its pipes."""
    try:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(proc.wait(), KILL_GRACE_SEC)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
    finally:
        if cancel_task is not None and not cancel_task.done():
            cancel_task.cancel()
        tasks = [wait_task, *pumps]
        if cancel_task is not None:
            tasks.append(cancel_task)
        for task in tasks:
            if task.done():
                continue
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(task, PUMP_GRACE_SEC)


async def _run_hermes(
    argv: list[str],
    session: taskbridge.Session,
    *,
    env: dict[str, str],
    cwd: str,
    on_line: Any,
    deadline: float | None,
    log_prefix: str = "hermes: ",
) -> taskbridge.Finished:
    """Runs Hermes in its own process group until exit, deadline or cancel.

    The group receives SIGTERM, then SIGKILL after `KILL_GRACE_SEC`, on timeout,
    `session.cancelled`, `taskbridge.Cancelled`, or task cancellation.

    Args:
      argv: Command and arguments for the Hermes process.
      session: Active task session.
      env: Subprocess environment.
      cwd: Subprocess working directory.
      on_line: Async callback for each stdout line.
      deadline: Monotonic Hermes deadline, or `None` when untimed.
      log_prefix: Prefix for stderr lines sent to the task log.

    Returns:
      A `taskbridge.Finished` with the exit code, stderr tail and stop flag.

    Raises:
      taskbridge.Cancelled: If the session was cancelled.
      asyncio.CancelledError: If the handler task was cancelled.
    """
    proc = await asyncio.create_subprocess_exec(
        *argv,
        env=env,
        cwd=cwd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    err: list[str] = []

    async def pump_out() -> None:
        async for line in taskbridge.lines(proc.stdout):
            with contextlib.suppress(Exception):
                await on_line(line)

    async def pump_err() -> None:
        async for line in taskbridge.lines(proc.stderr):
            text = line.decode("utf-8", "replace").rstrip()
            err.append(text[:2000])
            del err[:-50]
            print(f"{log_prefix}{text}", file=sys.stderr, flush=True)
            if text:
                await session.log(f"{log_prefix}{text}"[:2000])

    pumps: list[asyncio.Task[Any]] = []
    if on_line is not None:
        pumps.append(asyncio.create_task(pump_out()))
    pumps.append(asyncio.create_task(pump_err()))
    pump_set = set(pumps)
    wait_task = asyncio.create_task(proc.wait())
    cancelled_event = getattr(session, "cancelled", None)
    cancel_task = (
        asyncio.create_task(cancelled_event.wait())
        if isinstance(cancelled_event, asyncio.Event)
        else None
    )
    failure: BaseException | None = None
    stopped = False
    try:
        waiting: set[asyncio.Task[Any]] = {wait_task, *pumps}
        if cancel_task is not None:
            waiting.add(cancel_task)
        while True:
            timeout = (
                None if deadline is None else max(0.0, deadline - time.monotonic())
            )
            done, _ = await asyncio.wait(
                waiting, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if not done:
                stopped = True
                print(
                    f"{log_prefix}stopped at the time budget",
                    file=sys.stderr,
                    flush=True,
                )
                await session.log(f"{log_prefix}stopped at the time budget")
                break
            if cancel_task is not None and cancel_task in done:
                raise taskbridge.Cancelled()
            if wait_task in done:
                break
            for task in done & pump_set:
                if task.cancelled():
                    raise asyncio.CancelledError()
                exc = task.exception()
                if exc is not None:
                    raise exc
            waiting.difference_update(done)
    except (taskbridge.Cancelled, asyncio.CancelledError) as exc:
        failure = exc
    finally:
        await _shielded(_cleanup_process(proc, pumps, wait_task, cancel_task))
    for pump in pumps:
        if pump.done() and not pump.cancelled():
            exc = pump.exception()
            if isinstance(exc, (taskbridge.Cancelled, asyncio.CancelledError)):
                failure = failure or exc
    if failure is not None:
        raise failure
    code = proc.returncode if proc.returncode is not None and not stopped else -1
    return taskbridge.Finished(code, "\n".join(err), stopped)


async def solve(session: taskbridge.Session) -> str:
    """Runs Hermes on the task session and returns the final answer.

    Args:
      session: The active task session.

    Returns:
      The final message produced by Hermes.
    """
    started = time.monotonic()
    profile = task_profile(session.instruction)
    limits = getattr(session, "limits", None)
    total = limits.get("agent_timeout_sec") if isinstance(limits, dict) else None
    if isinstance(total, bool) or not isinstance(total, (int, float)) or total <= 0:
        total = None
    budget = plan_budget(total, started)
    throttle_task_io(session)
    events = Events(session)
    done = taskbridge.Finished(-1, "")
    cancelled = False
    try:
        with tempfile.TemporaryDirectory(
            prefix="hermes-", ignore_cleanup_errors=True
        ) as scratch:
            home = pathlib.Path(scratch)
            shutil.copytree(HERE / "task_env", home / "plugins" / "task_env")
            # hermes saves long command output to a local file and points the model at
            # it, but the model's file tools read the task container. A file at that
            # directory's path turns this off.
            (home / "cache").mkdir()
            (home / "cache" / "terminal-output").touch()
            query = home / "task.md"
            query.write_text(
                await harness.prepare_query(
                    session,
                    session.instruction,
                    profile,
                    digest_seconds=budget.digest,
                )
            )
            with ModelRelay(session, profile) as model_relay:
                provider, model, model_env = model_provider(model_relay)
                async with taskbridge.Relay(session) as relay:
                    # written as JSON, which is valid YAML, so serve.py does not need PyYAML
                    (home / "config.yaml").write_text(
                        json.dumps(
                            hermes_config(session, relay, model, model_relay),
                            indent=2,
                        )
                    )
                    # hermes would pick up OPENAI_* on its own; it gets only the relay
                    # token under the names its config reads
                    env = {
                        k: v
                        for k, v in relay.env().items()
                        if not k.startswith(SENSITIVE_ENV_PREFIXES)
                    }
                    env.update(
                        model_env,
                        **TIMEOUT_ENV,
                        HERMES_HOME=str(home),
                        TERMINAL_ENV="task",
                        TERMINAL_CWD=session.workdir,
                        TASK_WORKDIR=session.workdir,
                        TASKBRIDGE_DIR=str(HERE),
                        NO_COLOR="1",
                        TERM="dumb",
                    )
                    argv = [
                        HERMES,
                        "--yolo",
                        "chat",
                        "--query-file",
                        str(query),
                        "--format",
                        "stream-json",
                        "--model",
                        os.environ["MODEL_NAME"],
                        "--provider",
                        provider,
                        "--ignore-rules",
                        "--source",
                        "tool",
                    ]
                    if budget.deadline is not None:
                        left = budget.deadline - time.monotonic()
                        argv += ["--run-budget", str(run_budget(left))]
                    done = await _run_hermes(
                        argv,
                        session,
                        env=env,
                        cwd=str(home),
                        on_line=events.on_line,
                        deadline=budget.deadline,
                        log_prefix="hermes: ",
                    )
    except (taskbridge.Cancelled, asyncio.CancelledError):
        cancelled = True
    tokens = events.result.get("tokens")
    # attempts the relay already reported are charged once, never again here
    if isinstance(tokens, dict) and tokens and not model_relay.ledger.reported:
        n = {k: v for k, v in tokens.items() if isinstance(v, int)}
        # input_tokens counts cached prompt tokens too
        read = n.get("cache_read", 0)
        with contextlib.suppress(taskbridge.Cancelled, asyncio.CancelledError):
            await session.usage(
                os.environ["MODEL_NAME"],
                cache_read_tokens=read,
                output_tokens=n.get("output", 0),
                input_tokens=n.get("input", 0) + read + n.get("cache_write", 0),
            )
    if cancelled:
        return (
            events.answer
            or session.final_message
            or "hermes stopped before its time budget."
        )
    return (
        events.answer
        or session.final_message
        or f"hermes exited with code {done.code} without a final answer."
    )


if __name__ == "__main__":
    taskbridge.run(solve)
