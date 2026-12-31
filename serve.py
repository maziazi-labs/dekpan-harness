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
import base64
import contextlib
import dataclasses
import hashlib
import hmac
import http.client
import itertools
import json
import os
import pathlib
import re
import secrets
import shlex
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
        self.brake: str | None = None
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
                self.brake = "hard"
                return "hard"
            if self.exploration and committed >= EXPLORATION_TOKEN_CAP:
                self.brake = "exploration"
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

    def __init__(
        self,
        session: Any = None,
        profile: str | None = None,
        guard: LoopGuard | None = None,
    ):
        self.profile = normalize_profile(profile)
        self.model = os.environ["MODEL_NAME"]
        self.kind = provider_kind(self.model)
        self.token = secrets.token_hex(16)
        self.send_effort = os.environ.get("SEND_REASONING_EFFORT", "0") == "1"
        self.context_length = context_length(self.kind)
        self.max_output_tokens = max_output_tokens(self.kind)
        self.ledger = TokenLedger(session)
        self.guard = guard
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
                if relay.guard is not None and status == 200:
                    relay.guard.observe_model_response(
                        outgoing, wire, body, content_type
                    )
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


REPAIR_MIN_SECONDS = 120
REPAIR_MIN_TOKENS = 5_000_000
PRE_GATE_LABEL = "pre_gate"


def repair_budget_ok(seconds_left: Any, tokens_left: Any) -> bool:
    """Returns whether the remaining task budget allows one repair run.

    Equality passes and one unit below either threshold fails.
    """
    if isinstance(seconds_left, bool) or not isinstance(seconds_left, (int, float)):
        return False
    if isinstance(tokens_left, bool) or not isinstance(tokens_left, (int, float)):
        return False
    return seconds_left >= REPAIR_MIN_SECONDS and tokens_left >= REPAIR_MIN_TOKENS


def repair_seconds_left(session: Any, total: float | None, started: float) -> float:
    """Returns remaining task seconds, using `session.time_left` when present."""
    getter = getattr(session, "time_left", None)
    if callable(getter):
        try:
            value = getter()
        except Exception:  # noqa: BLE001 - fall back to the local budget clock
            value = None
        if not isinstance(value, bool) and isinstance(value, (int, float)):
            return float(value)
    if total is None:
        return float("inf")
    return float(total) - (time.monotonic() - started)


def repair_allowed(
    session: Any, ledger: TokenLedger, total: float | None, started: float
) -> bool:
    """Checks ENABLE_GATE_REPAIR plus the time and token thresholds."""
    if not gate_repair_enabled():
        return False
    seconds = repair_seconds_left(session, total, started)
    tokens = HARD_TOKEN_CAP - ledger.total
    return repair_budget_ok(seconds, tokens)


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


# --- Loop guard: normalization, intervention, reminder and last_valid snapshot ---
#
# The controller watches Hermes stream-json events while the agent explores.
# Repeated tool results are normalized and hashed so volatile timestamps,
# epochs, durations, PIDs and whitespace cannot hide a loop; only the first and
# last 8 KiB of the normalized result are hashed. Eight identical results queue
# one intervention note that task_env appends to the next tool result, leaving
# every earlier byte untouched. With digest enabled and no register after five
# tool turns one reminder is queued; writes are never blocked. Deliverable
# writes debounce file_gate to once per 120 s and a passing gate snapshots
# last_valid. Repeated stagnation or three pure-text model turns stops Hermes,
# restores last_valid when a passing snapshot exists and still returns an answer.

INTERVENTION_MARKER = "[HARNESS INTERVENTION]"
INTERVENTION_NOTE = (
    "The last 8 tool results are identical after removing volatile fields. "
    "Stop repeating the same call: inspect the actual state, change approach, "
    "or finish with your best answer."
)
REGISTER_REMINDER_NOTE = (
    "Reminder: /app/register.json is still missing after 5 tool turns. Write it "
    "and lock it with the lock-register command from the query; a missing "
    "register is allowed, but an invalid or unlocked register is not."
)
GUARD_NOTES_ENV = "HARNESS_GUARD_NOTES_DIR"
GUARD_NOTES_DIRNAME = "guard_notes"
STAGNANT_LIMIT = 8
REGISTER_REMINDER_TURNS = 5
PURE_TEXT_LIMIT = 3
FILE_GATE_DEBOUNCE_SEC = 120
LAST_VALID_LABEL = "last_valid"
GUARD_HASH_WINDOW = 8 << 10
GUARD_SNAPSHOTS_DIR = "/tmp/_ple_snapshots"

_ISO_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_DURATION_RE = re.compile(
    r"(?<![\w.])\d+(?:\.\d+)?\s*(?:ms|msecs?|milliseconds?|s|secs?|seconds?)\b",
    re.IGNORECASE,
)
_PID_RE = re.compile(r"\b(pid)[\"']?\s*[:=#]?\s*\d+\b", re.IGNORECASE)
_EPOCH_RE = re.compile(r"(?<![\d.])\d{10}(?![\d.])")
_SOLVER_POLL_RE = re.compile(
    r"(?:^|[;&|(]\s*|\bthen\s+|\bdo\s+)"
    r"(?:sleep|ps|pgrep|pstree|top|jobs|wait|kill\s+-0)\b",
    re.IGNORECASE,
)
_WRITE_TOOL_NAMES = frozenset(
    {"write_file", "edit_file", "patch", "apply_patch", "create_file"}
)
_TERMINAL_TOOL_NAMES = frozenset({"terminal", "bash", "shell", "exec"})
_WRITE_COMMAND_RE = re.compile(
    r"(?:>>?|\btee\b|\bcp\b|\bmv\b|\brm\b|\btouch\b|\bsed\s+-i\b|\bsoffice\b|"
    r"\bpython3?\b|\bunzip\b)",
    re.IGNORECASE,
)
_guard_note_seq = itertools.count(1)


def normalize_tool_result(text: str) -> str:
    """Removes volatile timestamps, epochs, durations, PIDs and whitespace."""
    value = text if isinstance(text, str) else ""
    value = _ISO_TIMESTAMP_RE.sub("<timestamp>", value)
    value = _DURATION_RE.sub("<duration>", value)
    value = _PID_RE.sub(r"\1 <pid>", value)
    value = _EPOCH_RE.sub("<epoch>", value)
    return " ".join(value.split())


def tool_result_digest(text: str) -> str:
    """Hashes the normalized first and last 8 KiB of one tool result."""
    data = normalize_tool_result(text).encode("utf-8", "replace")
    digest = hashlib.sha256()
    digest.update(data[:GUARD_HASH_WINDOW])
    digest.update(b"\0")
    digest.update(data[-GUARD_HASH_WINDOW:])
    return digest.hexdigest()


def is_solver_poll(name: str, arguments: Any) -> bool:
    """Returns whether a tool call only polls a running solver or process."""
    del name
    if not isinstance(arguments, dict):
        return False
    command = arguments.get("command")
    return isinstance(command, str) and bool(_SOLVER_POLL_RE.search(command))


def _under_workdir(token: str, workdir: str) -> bool:
    root = workdir.rstrip("/") or "/"
    if root == "/":
        return token.startswith("/")
    return token == root or token.startswith(root + "/")


def is_deliverable_write(name: str, arguments: Any, workdir: str) -> bool:
    """Returns whether a tool call writes a path under the task workdir."""
    if not isinstance(arguments, dict):
        return False
    tool = str(name or "").lower()
    if tool in _WRITE_TOOL_NAMES:
        for key in ("path", "file_path", "file", "target"):
            value = arguments.get(key)
            if isinstance(value, str) and _under_workdir(value, workdir):
                return True
        return False
    command = arguments.get("command")
    if tool in _TERMINAL_TOOL_NAMES and isinstance(command, str):
        if not _WRITE_COMMAND_RE.search(command):
            return False
        tokens = re.findall(r"[^\s'\"`;|&<>()]+", command)
        return any(_under_workdir(token, workdir) for token in tokens)
    return False


def queue_guard_note(notes_dir: str | os.PathLike[str], note: str) -> pathlib.Path:
    """Atomically queues one note for task_env to append to the next tool result."""
    directory = pathlib.Path(notes_dir)
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{next(_guard_note_seq):08d}-{secrets.token_hex(4)}.json"
    temp = directory / f".{name}.tmp"
    target = directory / name
    temp.write_text(json.dumps({"note": note}), encoding="utf-8")
    os.replace(temp, target)
    return target


def _exec_output(result: Any) -> str:
    if not isinstance(result, dict):
        return ""
    value = result.get("output", result.get("stdout", ""))
    return value if isinstance(value, str) else ""


def _last_json_object(text: Any) -> dict[str, Any] | None:
    if not isinstance(text, str):
        return None
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        with contextlib.suppress(ValueError):
            value = json.loads(line)
            if isinstance(value, dict):
                return value
    return None


def _payload_has_tool_calls(payload: Any, wire: str) -> bool:
    if not isinstance(payload, dict):
        return False
    if wire == "anthropic":
        block = payload.get("content_block")
        if (
            payload.get("type") == "content_block_start"
            and isinstance(block, dict)
            and block.get("type") == "tool_use"
        ):
            return True
        delta = payload.get("delta")
        if isinstance(delta, dict) and delta.get("type") == "tool_use":
            return True
        for holder in (payload, payload.get("message")):
            if not isinstance(holder, dict):
                continue
            content = holder.get("content")
            if isinstance(content, list) and any(
                isinstance(item, dict) and item.get("type") == "tool_use"
                for item in content
            ):
                return True
        return False
    choices = payload.get("choices")
    for choice in choices if isinstance(choices, list) else []:
        if not isinstance(choice, dict):
            continue
        for key in ("delta", "message"):
            part = choice.get(key)
            if isinstance(part, dict) and (
                part.get("tool_calls") or part.get("function_call")
            ):
                return True
    return False


def _has_tool_calls(body: bytes, content_type: str, wire: str) -> bool:
    if "text/event-stream" not in content_type.lower():
        try:
            return _payload_has_tool_calls(json.loads(body), wire)
        except ValueError:
            return False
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
        if _payload_has_tool_calls(event, wire):
            return True
    return False


def _gate_command(subcommand: str, instruction: str, workdir: str) -> str:
    payload = base64.b64encode(instruction.encode("utf-8")).decode("ascii")
    instruction_path = f"{harness.WORK_DIR}/instruction.md"
    return (
        f"mkdir -p {shlex.quote(harness.WORK_DIR)} && "
        f"printf %s {shlex.quote(payload)} | base64 -d > "
        f"{shlex.quote(instruction_path)} && "
        f"python3 {shlex.quote(harness.HELPER_PATH)} {subcommand} "
        f"--instruction-file {shlex.quote(instruction_path)} "
        f"--source {shlex.quote(workdir)} "
        f"--tools-dir {shlex.quote(harness.TOOLS_DIR)}"
    )


def _snapshot_command(label: str, workdir: str, action: str = "save") -> str:
    return (
        f"python3 {shlex.quote(harness.HELPER_PATH)} snapshot {action} "
        f"{shlex.quote(label)} --source {shlex.quote(workdir)} "
        f"--tools-dir {shlex.quote(harness.TOOLS_DIR)} "
        f"--snapshots-dir {shlex.quote(GUARD_SNAPSHOTS_DIR)}"
    )


async def _exec_view(
    session: Any, command: str, timeout_sec: int = 60
) -> dict[str, Any] | None:
    try:
        result = await session.exec(command, timeout_sec=timeout_sec)
    except (taskbridge.Cancelled, asyncio.CancelledError):
        raise
    except Exception:  # noqa: BLE001 - a failed check degrades to no repair
        return None
    if not isinstance(result, dict) or result.get("ok") is False:
        return None
    if result.get("timed_out") or result.get("exit_code") not in (0, None):
        return None
    view = _last_json_object(_exec_output(result))
    return view if isinstance(view, dict) else None


def _view_rank(view: Any) -> list[int] | None:
    if not isinstance(view, dict) or not isinstance(view.get("rank"), list):
        return None
    rank = view["rank"]
    if not rank or any(
        isinstance(value, bool) or not isinstance(value, int) for value in rank
    ):
        return None
    return [int(value) for value in rank]


def _confirmed_defects(view: Any) -> list[dict[str, Any]]:
    if not isinstance(view, dict) or not isinstance(view.get("defects"), list):
        return []
    return [
        defect
        for defect in view["defects"]
        if isinstance(defect, dict) and defect.get("status") == "CONFIRMED_DEFECT"
    ]


def _deliverables(view: Any) -> list[str]:
    if not isinstance(view, dict):
        return []
    gate = view.get("file_gate")
    source = gate if isinstance(gate, dict) else view
    targets = source.get("targets")
    paths: list[str] = []
    if isinstance(targets, list):
        for target in targets:
            if not isinstance(target, dict):
                continue
            path = target.get("path")
            if (
                isinstance(path, str)
                and path
                and target.get("status") == "ok"
                and path not in paths
            ):
                paths.append(path)
    return sorted(paths)


def _has_outstanding_mcp(defects: Any) -> bool:
    return any(
        isinstance(defect, dict) and defect.get("code") == "mcp_evidence"
        for defect in defects or []
    )


_MCP_SAFE_METHODS = frozenset(
    {
        "initialize",
        "ping",
        "tools/list",
        "resources/list",
        "resources/templates/list",
        "prompts/list",
        "resources/read",
        "completion/complete",
        "logging/setLevel",
        "roots/list",
    }
)
_MCP_SAFE_TOOL_HEADS = frozenset(
    {
        "get",
        "list",
        "read",
        "search",
        "query",
        "fetch",
        "describe",
        "lookup",
        "find",
        "retrieve",
        "count",
        "inspect",
        "preview",
        "show",
        "stat",
        "ping",
        "health",
        "whoami",
    }
)


def _mcp_tool_is_mutation(name: Any) -> bool:
    if not isinstance(name, str) or not name.strip():
        return True
    normalized = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return normalized.split("_", 1)[0] not in _MCP_SAFE_TOOL_HEADS


def _mcp_fingerprints(fields: dict[str, Any]) -> list[str]:
    http_method = str(fields.get("method") or "GET").upper()
    if http_method in ("GET", "HEAD", "OPTIONS"):
        return []
    url = str(fields.get("url") or "")
    body = b""
    raw = fields.get("body_b64")
    if isinstance(raw, str):
        with contextlib.suppress(Exception):
            body = base64.b64decode(raw, validate=True)
    try:
        payload = json.loads(body) if body else None
    except ValueError:
        payload = None
    if payload is None:
        return [f"{url}|{http_method}|raw|{hashlib.sha256(body).hexdigest()}"]
    items = payload if isinstance(payload, list) else [payload]
    fingerprints: list[str] = []
    for item in items:
        if not isinstance(item, dict) or not item.get("method"):
            digest = hashlib.sha256(body).hexdigest()
            fingerprints.append(f"{url}|{http_method}|raw|{digest}")
            continue
        rpc = str(item["method"])
        if rpc in _MCP_SAFE_METHODS or rpc.startswith("notifications/"):
            continue
        params = item.get("params")
        if rpc == "tools/call":
            name = params.get("name") if isinstance(params, dict) else None
            if not _mcp_tool_is_mutation(name):
                continue
        canonical = {
            "method": rpc,
            "params": params if isinstance(params, dict) else {},
        }
        encoded = json.dumps(
            canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        fingerprints.append(f"{url}|{http_method}|{encoded}")
    return fingerprints


class MCPMutationGuard:
    """Denies duplicate or unconfirmed non-idempotent MCP mutations."""

    def __init__(self, session: Any):
        self.session = session
        self.phase = "exploration"
        self.outstanding = False
        self.executed: set[str] = set()
        self.repair_mutations = 0
        self.denied: list[str] = []
        self._installed = False

    def install(self) -> None:
        request = getattr(self.session, "request", None)
        if not callable(request) or self._installed:
            return

        async def guarded(kind: str, **fields: Any) -> dict[str, Any]:
            denial = self._denial(kind, fields)
            if denial is not None:
                self.denied.append(denial)
                return {"ok": False, "error": denial}
            return await request(kind, **fields)

        self.session.request = guarded
        self._installed = True

    def _denial(self, kind: str, fields: dict[str, Any]) -> str | None:
        if kind != "http":
            return None
        fingerprints = _mcp_fingerprints(fields)
        if any(fingerprint in self.executed for fingerprint in fingerprints):
            return "harness: duplicate non-idempotent MCP mutation denied"
        if (
            self.phase == "repair"
            and fingerprints
            and (not self.outstanding or self.repair_mutations)
        ):
            return (
                "harness: non-idempotent MCP mutation denied without a "
                "confirmed outstanding action"
            )
        self.executed.update(fingerprints)
        if self.phase == "repair" and fingerprints:
            self.repair_mutations += 1
        return None


def _structured_final(
    status: str,
    reason: str,
    answer: str,
    *,
    deliverables: Any = None,
    repair: dict[str, Any] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "status": status,
        "reason": reason,
        "answer": answer,
        "deliverables": list(deliverables or []),
    }
    if repair is not None:
        payload["repair"] = repair
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class LoopGuard:
    """Detects repeated results and stops a loop with one in-band intervention."""

    def __init__(
        self,
        session: Any,
        notes_dir: str | os.PathLike[str],
        *,
        workdir: str | None = None,
    ):
        self.session = session
        self.notes_dir = pathlib.Path(notes_dir)
        self.notes_dir.mkdir(parents=True, exist_ok=True)
        self.workdir = workdir or getattr(session, "workdir", None) or "/app"
        self.stop_event = asyncio.Event()
        self.terminated = False
        self.reason = ""
        self.last_valid = False
        self._loop: asyncio.AbstractEventLoop | None = None
        with contextlib.suppress(RuntimeError):
            self._loop = asyncio.get_running_loop()
        self._tools: dict[str, dict[str, Any]] = {}
        self._last_digest: str | None = None
        self._stagnant = 0
        self._intervened = False
        self._tool_turns = 0
        self._register_checked = False
        self._register_reminded = False
        self._pure_text = 0
        self._last_gate_at: float | None = None

    def queue_intervention(self) -> None:
        queue_guard_note(self.notes_dir, f"{INTERVENTION_NOTE}\n{INTERVENTION_MARKER}")
        self._intervened = True

    def terminate(self, reason: str) -> None:
        """Stops Hermes once; callable from the model relay thread too."""
        if self.terminated:
            return
        self.terminated = True
        self.reason = reason
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self.stop_event.set)
        else:
            self.stop_event.set()

    def observe_model_response(
        self,
        outgoing: Any,
        wire: str,
        body: bytes,
        content_type: str,
    ) -> bool | None:
        """Counts main model responses that contain no tool call."""
        if not isinstance(outgoing, dict) or not outgoing.get("tools"):
            return None
        if _has_tool_calls(body, content_type, wire):
            self._pure_text = 0
            return True
        self._pure_text += 1
        if self._pure_text >= PURE_TEXT_LIMIT:
            self.terminate("three pure-text turns")
        return False

    async def on_event(self, event: Any) -> None:
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind == "tool_use":
            key = event.get("tool_call_id") or event.get("name")
            if isinstance(key, str) and key:
                self._tools[key] = event
                if len(self._tools) > 256:
                    self._tools.pop(next(iter(self._tools)))
        elif kind == "tool_result":
            await self._on_tool_result(event)

    async def _on_tool_result(self, event: dict[str, Any]) -> None:
        if self.terminated:
            return
        name = str(event.get("name") or "")
        key = event.get("tool_call_id") or name
        started = self._tools.pop(key, None) or {}
        arguments = started.get("input") if isinstance(started, dict) else None
        output = event.get("output")
        output = output if isinstance(output, str) else ""
        self._tool_turns += 1
        await self._maybe_remind_register()
        if not is_solver_poll(name, arguments):
            digest = tool_result_digest(output)
            if digest == self._last_digest:
                self._stagnant += 1
            else:
                self._last_digest = digest
                self._stagnant = 1
            if self._stagnant >= 2 * STAGNANT_LIMIT:
                self.terminate("repeated stagnation")
                return
            if self._stagnant >= STAGNANT_LIMIT and not self._intervened:
                self.queue_intervention()
                await self._log("loop guard: queued one intervention")
        if not event.get("is_error") and is_deliverable_write(
            name, arguments, self.workdir
        ):
            await self._maybe_gate()

    async def _maybe_remind_register(self) -> None:
        if self._register_checked or self._tool_turns < REGISTER_REMINDER_TURNS:
            return
        if not harness.digest_enabled():
            return
        self._register_checked = True
        if await self._register_present():
            return
        self._register_reminded = True
        queue_guard_note(self.notes_dir, REGISTER_REMINDER_NOTE)
        await self._log("loop guard: queued one register reminder")

    async def _register_present(self) -> bool:
        app_register = f"{self.workdir.rstrip('/')}/register.json"
        backup = f"{harness.TOOLS_DIR}/register.json"
        command = (
            f"test -f {shlex.quote(app_register)} || test -f {shlex.quote(backup)}"
        )
        try:
            result = await self.session.exec(command, timeout_sec=30)
        except Exception:  # noqa: BLE001 - an unknown register is not reminded
            return True
        if not isinstance(result, dict) or result.get("ok") is False:
            return True
        return result.get("exit_code", 1) == 0

    def _gate_command(self) -> str:
        instruction = getattr(self.session, "instruction", "") or ""
        return _gate_command("file_gate", instruction, self.workdir)

    def _snapshot_command(self) -> str:
        return _snapshot_command(LAST_VALID_LABEL, self.workdir)

    async def _exec(self, command: str, timeout_sec: int) -> dict[str, Any] | None:
        try:
            result = await self.session.exec(command, timeout_sec=timeout_sec)
        except Exception:  # noqa: BLE001 - a failed gate degrades to no snapshot
            return None
        if not isinstance(result, dict) or result.get("ok") is False:
            return None
        if result.get("timed_out"):
            return None
        return result

    async def _maybe_gate(self) -> None:
        now = time.monotonic()
        if (
            self._last_gate_at is not None
            and now - self._last_gate_at < FILE_GATE_DEBOUNCE_SEC
        ):
            return
        self._last_gate_at = now
        result = await self._exec(self._gate_command(), 60)
        view = _last_json_object(_exec_output(result))
        if (
            result is None
            or result.get("exit_code") not in (0, None)
            or not isinstance(view, dict)
            or view.get("pass") is not True
        ):
            return
        saved = await self._exec(self._snapshot_command(), 120)
        snapshot = _last_json_object(_exec_output(saved))
        if (
            saved is not None
            and saved.get("exit_code") in (0, None)
            and isinstance(snapshot, dict)
            and snapshot.get("label") == LAST_VALID_LABEL
        ):
            self.last_valid = True
            await self._log("loop guard: saved the last_valid snapshot")

    async def restore(self) -> bool:
        """Restores last_valid when a passing gate saved one."""
        if not self.last_valid:
            return False
        command = _snapshot_command(LAST_VALID_LABEL, self.workdir, "restore")
        result = await self._exec(command, 120)
        view = _last_json_object(_exec_output(result))
        restored = bool(
            result is not None
            and result.get("exit_code") in (0, None)
            and isinstance(view, dict)
            and view.get("verified") is True
        )
        if restored:
            await self._log("loop guard: restored the last_valid snapshot")
        return restored

    async def _log(self, text: str) -> None:
        with contextlib.suppress(Exception):
            await self.session.log(text)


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
        self.guard: LoopGuard | None = None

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
        if self.guard is not None and kind is not None:
            with contextlib.suppress(Exception):
                await self.guard.on_event(event)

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
    stop_task: asyncio.Task[Any] | None = None,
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
        for task in (cancel_task, stop_task):
            if task is not None and not task.done():
                task.cancel()
        tasks = [wait_task, *pumps]
        if cancel_task is not None:
            tasks.append(cancel_task)
        if stop_task is not None:
            tasks.append(stop_task)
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
    stop_event: asyncio.Event | None = None,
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
    stop_task = (
        asyncio.create_task(stop_event.wait()) if stop_event is not None else None
    )
    failure: BaseException | None = None
    stopped = False
    try:
        waiting: set[asyncio.Task[Any]] = {wait_task, *pumps}
        if cancel_task is not None:
            waiting.add(cancel_task)
        if stop_task is not None:
            waiting.add(stop_task)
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
            if stop_task is not None and stop_task in done:
                stopped = True
                print(
                    f"{log_prefix}stopped by the loop guard",
                    file=sys.stderr,
                    flush=True,
                )
                await session.log(f"{log_prefix}stopped by the loop guard")
                break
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
        await _shielded(
            _cleanup_process(proc, pumps, wait_task, cancel_task, stop_task)
        )
    for pump in pumps:
        if pump.done() and not pump.cancelled():
            exc = pump.exception()
            if isinstance(exc, (taskbridge.Cancelled, asyncio.CancelledError)):
                failure = failure or exc
    if failure is not None:
        raise failure
    code = proc.returncode if proc.returncode is not None and not stopped else -1
    return taskbridge.Finished(code, "\n".join(err), stopped)


async def _restore_pre_gate(session: Any, workdir: str) -> bool:
    view = await _exec_view(
        session, _snapshot_command(PRE_GATE_LABEL, workdir, "restore"), 120
    )
    return isinstance(view, dict) and view.get("verified") is True


async def solve(session: taskbridge.Session) -> str:
    """Runs Hermes and, when enabled, at most one bounded gate repair.

    Args:
      session: The active task session.

    Returns:
      The final message produced by Hermes, or a structured JSON result when
      `ENABLE_GATE_REPAIR=1`.
    """
    started = time.monotonic()
    profile = task_profile(session.instruction)
    limits = getattr(session, "limits", None)
    total = limits.get("agent_timeout_sec") if isinstance(limits, dict) else None
    if isinstance(total, bool) or not isinstance(total, (int, float)) or total <= 0:
        total = None
    budget = plan_budget(total, started)
    throttle_task_io(session)
    mcp_guard = MCPMutationGuard(session)
    mcp_guard.install()
    events = Events(session)
    final_events = events
    done = taskbridge.Finished(-1, "")
    final_done = done
    cancelled = False
    guard: LoopGuard | None = None
    final_guard: LoopGuard | None = None
    model_relay: ModelRelay | None = None
    repair_info: dict[str, Any] = {
        "attempted": False,
        "snapshot": False,
        "accepted": None,
        "rolled_back": False,
        "rank_before": None,
        "rank_after": None,
        "reason": None,
    }
    deliverables: list[str] = []
    original_message = ""
    workdir = getattr(session, "workdir", None) or "/app"
    instruction = getattr(session, "instruction", "") or ""
    try:
        with tempfile.TemporaryDirectory(
            prefix="hermes-", ignore_cleanup_errors=True
        ) as scratch:
            root = pathlib.Path(scratch)
            query_text = await harness.prepare_query(
                session,
                session.instruction,
                profile,
                digest_seconds=budget.digest,
            )
            with ModelRelay(session, profile, guard=None) as model_relay:
                async with taskbridge.Relay(session) as relay:

                    async def run_once(
                        name: str, text: str, deadline: float | None, prefix: str
                    ) -> tuple[taskbridge.Finished, Events, LoopGuard]:
                        home = root / name
                        shutil.copytree(
                            HERE / "task_env", home / "plugins" / "task_env"
                        )
                        # hermes saves long command output to a local file and
                        # points the model at it, but the model's file tools read
                        # the task container. A file at that path turns this off.
                        (home / "cache").mkdir()
                        (home / "cache" / "terminal-output").touch()
                        run_guard = LoopGuard(session, home / GUARD_NOTES_DIRNAME)
                        run_events = Events(session)
                        run_events.guard = run_guard
                        model_relay.guard = run_guard
                        query = home / "task.md"
                        query.write_text(text)
                        provider, model, model_env = model_provider(model_relay)
                        # written as JSON, which is valid YAML, so no PyYAML
                        (home / "config.yaml").write_text(
                            json.dumps(
                                hermes_config(session, relay, model, model_relay),
                                indent=2,
                            )
                        )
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
                            HARNESS_GUARD_NOTES_DIR=str(run_guard.notes_dir),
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
                        if deadline is not None:
                            left = deadline - time.monotonic()
                            argv += ["--run-budget", str(run_budget(left))]
                        finished = await _run_hermes(
                            argv,
                            session,
                            env=env,
                            cwd=str(home),
                            on_line=run_events.on_line,
                            deadline=deadline,
                            log_prefix=prefix,
                            stop_event=run_guard.stop_event,
                        )
                        return finished, run_events, run_guard

                    done, events, guard = await run_once(
                        "exploration", query_text, budget.deadline, "hermes: "
                    )
                    final_done, final_events, final_guard = done, events, guard
                    # restore the exploration last_valid state before pre_gate so
                    # rollback lands on the final exploration state, not earlier bytes
                    if guard.terminated and not cancelled:
                        with contextlib.suppress(Exception):
                            await guard.restore()
                    original_message = events.answer or session.final_message
                    if repair_allowed(session, model_relay.ledger, total, started):
                        saved = await _exec_view(
                            session, _snapshot_command(PRE_GATE_LABEL, workdir), 120
                        )
                        if (
                            isinstance(saved, dict)
                            and saved.get("label") == PRE_GATE_LABEL
                        ):
                            repair_info["snapshot"] = True
                            gate_view = await _exec_view(
                                session,
                                _gate_command("file_gate", instruction, workdir),
                                90,
                            )
                            cover = await _exec_view(
                                session,
                                _gate_command("verify_coverage", instruction, workdir),
                                120,
                            )
                            rank_before = _view_rank(cover)
                            defects = _confirmed_defects(cover)
                            deliverables = _deliverables(cover or gate_view)
                            repair_info["rank_before"] = rank_before
                            if (
                                gate_view is not None
                                and cover is not None
                                and rank_before is not None
                                and defects
                            ):
                                repair_info["attempted"] = True
                                model_relay.ledger.exploration = False
                                mcp_guard.phase = "repair"
                                mcp_guard.outstanding = (
                                    _has_outstanding_mcp(defects)
                                    and not mcp_guard.executed
                                )
                                repair_query = harness.build_repair_query(
                                    query_text, cover
                                )
                                repair_deadline = (
                                    None
                                    if budget.deadline is None
                                    else budget.deadline + budget.gate
                                )
                                try:
                                    (
                                        done_after,
                                        events_after,
                                        guard_after,
                                    ) = await run_once(
                                        "repair",
                                        repair_query,
                                        repair_deadline,
                                        "hermes repair: ",
                                    )
                                except (taskbridge.Cancelled, asyncio.CancelledError):
                                    restored = await _restore_pre_gate(session, workdir)
                                    repair_info["accepted"] = False
                                    repair_info["rolled_back"] = restored
                                    repair_info["reason"] = "cancelled"
                                    session.final_message = original_message
                                    raise
                                final_done = done_after
                                final_events = events_after
                                final_guard = guard_after
                                repair_message = (
                                    events_after.answer
                                    or "".join(events_after.tail).strip()
                                )
                                if guard_after.terminated and not cancelled:
                                    with contextlib.suppress(Exception):
                                        await guard_after.restore()
                                gate_after = await _exec_view(
                                    session,
                                    _gate_command("file_gate", instruction, workdir),
                                    90,
                                )
                                cover_after = await _exec_view(
                                    session,
                                    _gate_command(
                                        "verify_coverage", instruction, workdir
                                    ),
                                    120,
                                )
                                rank_after = _view_rank(cover_after)
                                repair_info["rank_after"] = rank_after
                                verified = (
                                    gate_after is not None
                                    and cover_after is not None
                                    and rank_after is not None
                                )
                                regressed = not verified or harness.rank_regressed(
                                    rank_before, rank_after
                                )
                                if regressed:
                                    restored = await _restore_pre_gate(session, workdir)
                                    repair_info["accepted"] = False
                                    repair_info["rolled_back"] = restored
                                    repair_info["reason"] = (
                                        "failed verification"
                                        if not verified
                                        else "rank regression"
                                    )
                                    session.final_message = original_message
                                else:
                                    repair_info["accepted"] = True
                                    repair_info["reason"] = "rank preserved"
                                    deliverables = _deliverables(
                                        cover_after or gate_after
                                    )
                                    events = events_after
                                    if repair_message:
                                        session.final_message = repair_message
                                    else:
                                        repair_message = (
                                            "gate repair accepted with deliverables: "
                                            + ", ".join(deliverables)
                                            if deliverables
                                            else "gate repair accepted"
                                        )
                                        session.final_message = repair_message
                                        repair_info["reason"] = (
                                            "rank preserved; final message "
                                            "derived from deliverables"
                                        )
    except (taskbridge.Cancelled, asyncio.CancelledError):
        cancelled = True
    tokens = final_events.result.get("tokens")
    # attempts the relay already reported are charged once, never again here
    if (
        isinstance(tokens, dict)
        and tokens
        and model_relay is not None
        and not model_relay.ledger.reported
    ):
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
    answer = events.answer or session.final_message
    if not gate_repair_enabled():
        if cancelled:
            return answer or "hermes stopped before its time budget."
        if guard is not None and guard.terminated:
            return (
                answer
                or f"hermes stopped by the loop guard ({guard.reason}) "
                "without a final answer."
            )
        return answer or f"hermes exited with code {done.code} without a final answer."
    if cancelled:
        status, reason = "cancelled", "cancelled"
    elif model_relay is not None and model_relay.ledger.brake == "hard":
        status, reason = "token_brake", "hard token cap reached"
    elif final_guard is not None and final_guard.terminated:
        status, reason = "loop", final_guard.reason
    elif model_relay is not None and model_relay.ledger.brake == "exploration":
        status, reason = "token_brake", "exploration token cap reached"
    else:
        status, reason = "success", "completed"
    if not answer:
        if cancelled:
            answer = "hermes stopped before its time budget."
        elif final_guard is not None and final_guard.terminated:
            answer = (
                f"hermes stopped by the loop guard ({final_guard.reason}) "
                "without a final answer."
            )
        else:
            answer = (
                f"hermes exited with code {final_done.code} without a final answer."
            )
    return _structured_final(
        status,
        reason,
        answer,
        deliverables=deliverables,
        repair=repair_info,
    )


if __name__ == "__main__":
    taskbridge.run(solve)
