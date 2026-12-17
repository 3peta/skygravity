"""Role-aware provider factory routing `live`, `decider`, `grounder`, and `planner` across backends."""

from __future__ import annotations

import dataclasses
from typing import Any, Mapping

from ..config import SkyGravityConfig
from .decider import GeminiDecisionClient, HttpPostFn, OfflineHeuristicDecider
from .gemini_live import GeminiLiveClient, LiveSessionConfig
from .grounder import GeminiVisionGrounder
from .openai_compat import (
    AnthropicDecisionClient,
    AnthropicVisionGrounder,
    ChatPlannerClient,
    OpenAICompatibleDecisionClient,
    OpenAICompatibleVisionGrounder,
)
from .openai_realtime import OpenAIRealtimeLiveClient


def create_decider(
    config: SkyGravityConfig,
    env: Mapping[str, str] | None = None,
    *,
    http_post: HttpPostFn | None = None,
) -> Any:
    ep = config.resolve_role_endpoint("decider", env=env)
    key_provider = lambda: config.resolve_role_endpoint("decider", env=env).api_key(env) or None

    if ep.protocol == "offline":
        return OfflineHeuristicDecider()
    if ep.protocol == "openai_compat":
        return OpenAICompatibleDecisionClient(
            api_key=ep.api_key(env),
            model=ep.model,
            base_url=ep.base_url,
            provider=ep.provider,
            use_logprobs=ep.use_logprobs,
            keyless_allowed=ep.keyless_allowed,
            extra_headers=ep.extra_headers,
            http_post=http_post,
            api_key_provider=key_provider,
        )
    if ep.protocol == "anthropic":
        return AnthropicDecisionClient(
            api_key=ep.api_key(env),
            model=ep.model,
            base_url=ep.base_url,
            provider=ep.provider,
            extra_headers=ep.extra_headers,
            http_post=http_post,
            api_key_provider=key_provider,
        )
    return GeminiDecisionClient(
        api_key=ep.api_key(env),
        model=ep.model or "gemini-decision-2",
        base_url=ep.base_url or config.gemini_base_url,
        http_post=http_post,
        api_key_provider=key_provider,
    )


def create_grounder(
    config: SkyGravityConfig,
    env: Mapping[str, str] | None = None,
    *,
    http_post: HttpPostFn | None = None,
) -> Any:
    ep = config.resolve_role_endpoint("grounder", env=env)
    key_provider = lambda: config.resolve_role_endpoint("grounder", env=env).api_key(env) or None

    if ep.protocol == "offline":
        return None
    if ep.protocol == "openai_compat":
        return OpenAICompatibleVisionGrounder(
            api_key=ep.api_key(env),
            model=ep.model,
            base_url=ep.base_url,
            provider=ep.provider,
            keyless_allowed=ep.keyless_allowed,
            extra_headers=ep.extra_headers,
            http_post=http_post,
            api_key_provider=key_provider,
        )
    if ep.protocol == "anthropic":
        return AnthropicVisionGrounder(
            api_key=ep.api_key(env),
            model=ep.model,
            base_url=ep.base_url,
            provider=ep.provider,
            extra_headers=ep.extra_headers,
            http_post=http_post,
            api_key_provider=key_provider,
        )
    return GeminiVisionGrounder(
        api_key=ep.api_key(env),
        model=ep.model or "gemini-3.5-flash-lite",
        base_url=ep.base_url or config.gemini_base_url,
        http_post=http_post,
        api_key_provider=key_provider,
    )


def create_live_client(
    config: SkyGravityConfig,
    live_cfg: LiveSessionConfig | None = None,
    env: Mapping[str, str] | None = None,
    **kwargs: Any,
) -> Any:
    ep = config.resolve_role_endpoint("live", env=env)
    if live_cfg is None:
        eff_cfg = LiveSessionConfig(model=ep.model, max_fps=config.max_fps)
    else:
        eff_cfg = dataclasses.replace(live_cfg, model=ep.model)

    if ep.protocol == "openai_compat":
        return OpenAIRealtimeLiveClient(
            cfg=eff_cfg,
            api_key=ep.api_key(env),
            base_url=ep.base_url,
            extra_headers=ep.extra_headers,
            **kwargs,
        )
    return GeminiLiveClient(
        cfg=eff_cfg,
        api_key=ep.api_key(env),
        base_url=ep.base_url or config.gemini_base_url,
        **kwargs,
    )


def create_leader(
    config: SkyGravityConfig,
    env: Mapping[str, str] | None = None,
    *,
    http_post: HttpPostFn | None = None,
) -> ChatPlannerClient:
    ep = config.resolve_role_endpoint("leader", env=env)
    key_provider = lambda: config.resolve_role_endpoint("leader", env=env).api_key(env) or None
    return ChatPlannerClient(
        protocol=ep.protocol,
        api_key=ep.api_key(env),
        model=ep.model,
        base_url=ep.base_url,
        provider=ep.provider,
        keyless_allowed=ep.keyless_allowed,
        extra_headers=ep.extra_headers,
        http_post=http_post,
        api_key_provider=key_provider,
    )


def create_worker(
    config: SkyGravityConfig,
    env: Mapping[str, str] | None = None,
    *,
    http_post: HttpPostFn | None = None,
) -> ChatPlannerClient:
    ep = config.resolve_role_endpoint("worker", env=env)
    key_provider = lambda: config.resolve_role_endpoint("worker", env=env).api_key(env) or None
    return ChatPlannerClient(
        protocol=ep.protocol,
        api_key=ep.api_key(env),
        model=ep.model,
        base_url=ep.base_url,
        provider=ep.provider,
        keyless_allowed=ep.keyless_allowed,
        extra_headers=ep.extra_headers,
        http_post=http_post,
        api_key_provider=key_provider,
    )


def create_planner(
    config: SkyGravityConfig,
    env: Mapping[str, str] | None = None,
    *,
    http_post: HttpPostFn | None = None,
) -> ChatPlannerClient:
    """Create legacy `--goal` / fallback planner client (`planner` role)."""
    ep = config.resolve_role_endpoint("planner", env=env)
    key_provider = lambda: config.resolve_role_endpoint("planner", env=env).api_key(env) or None
    return ChatPlannerClient(
        protocol=ep.protocol,
        api_key=ep.api_key(env),
        model=ep.model,
        base_url=ep.base_url,
        provider=ep.provider,
        keyless_allowed=ep.keyless_allowed,
        extra_headers=ep.extra_headers,
        http_post=http_post,
        api_key_provider=key_provider,
    )
