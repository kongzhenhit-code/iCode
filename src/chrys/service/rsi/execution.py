# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Identify comparable verified runs using declared behavior, never connection settings."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict
from typing import Any

from chrys.service.profiles.agents.schema import AgentProfile, MCPServerConfig
from chrys.service.profiles.models.schema import ModelProfile
from chrys.service.rsi.errors import RsiBadRequest

_GENERATION = (
    "temperature",
    "top_p",
    "top_k",
    "seed",
    "reasoning_effort",
    "max_tokens",
    "max_completion_tokens",
    "max_output_tokens",
    "presence_penalty",
    "frequency_penalty",
    "min_p",
    "verbosity",
    "parallel_tool_calls",
    "enable_thinking",
    "thinking_budget",
)


def _generation(options: dict[str, Any]) -> dict[str, Any]:
    # Do not evaluate model option templates or read arbitrary headers and extra fields.
    result = {k: options[k] for k in _GENERATION if k in options and isinstance(options[k], str | int | float)}
    for key, fields in (("reasoning", ("effort",)), ("thinking", ("type", "budget_tokens"))):
        nested = options.get(key)
        if isinstance(nested, dict):
            result[key] = {k: nested[k] for k in fields if k in nested and isinstance(nested[k], str | int | float)}
    return result


def _mcp_visibility(server: MCPServerConfig) -> dict[str, Any]:
    from chrys.service.mcp.result_limits import resolve_mcp_result_cap

    # Enumerate declarations only. Serializing a server would include connection and process settings.
    allowed = server.allowed_tools
    return {
        "name": server.name,
        "transport": server.transport,
        "enabled": server.enabled,
        "tool_name_prefix": server.tool_name_prefix,
        "load_prompts": server.load_prompts,
        "expose_instructions": server.expose_instructions,
        "allowed_tools": None if allowed is None else sorted(set(allowed)),
        "use_progressive_disclosure": server.use_progressive_disclosure,
        "always_load": sorted(set(server.always_load)),
        "result_token_cap": resolve_mcp_result_cap(server.max_tool_result_tokens),
    }


def execution_fingerprint(
    subject: AgentProfile, model: ModelProfile, *, policy: str, timeout: float, strict: bool
) -> str:
    """Group repeated evaluations. A digest does not attest to the backend or external tools."""
    if not math.isfinite(timeout) or timeout <= 0:
        raise RsiBadRequest("Verified evaluation requires a finite positive timeout")
    try:
        options = json.loads(model.chat_options.strip() or "{}")
    except ValueError, RecursionError:
        raise RsiBadRequest("Invalid model options for verified evaluation") from None
    if not isinstance(options, dict):
        raise RsiBadRequest("Verified evaluation requires a JSON object for model options")
    extra = options.get("extra_body")
    payload = {
        "schema": 1,
        "policy": policy,
        "timeout": float(timeout),
        "strict": strict,
        "model": {
            "provider": model.provider,
            "api_style": model.api_style,
            "model_id": model.model_id,
            "max_context_tokens": model.max_context_tokens,
            "max_output_tokens": model.max_output_tokens,
            "stream": model.stream,
            "vision": model.vision,
            "thinking_block_binding": model.thinking_block_binding,
            "auto_interleaved_thinking": model.auto_interleaved_thinking,
            "generation": _generation(options),
            "extra_generation": _generation(extra) if isinstance(extra, dict) else {},
        },
        "agent": {
            "instructions": subject.instructions,
            "builtins": subject.tools.builtins,
            "mcp": [_mcp_visibility(server) for server in subject.tools.mcp],
            "extensions": subject.extensions,
            "skills": asdict(subject.skills),
            "sub_agents": asdict(subject.sub_agents),
            "compaction": asdict(subject.compaction),
            "memory": asdict(subject.memory),
        },
    }
    try:
        raw = json.dumps(payload, allow_nan=False, sort_keys=True, separators=(",", ":"))
    except TypeError, ValueError, RecursionError:
        raise RsiBadRequest("Unsupported settings for verified evaluation") from None
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
