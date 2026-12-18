"""OpenAI-compatible, Anthropic, and multi-provider ChatPlanner clients (stdlib urllib + asyncio)."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import re
import time
import urllib.error
from typing import Any, Callable, Mapping, Sequence

from ..config import is_loopback_url
from ..core.contracts import (
    BBoxPx,
    DecisionAnswer,
    DecisionQuestion,
    Frame,
    Observation,
    SceneDelta,
)
from .decider import (
    DEFAULT_GEMINI_BASE,
    HttpPostFn,
    OfflineHeuristicDecider,
    _clamp_prob,
    _classify_provider_error,
    _default_http_post,
    _normalize_choice_value,
)

DEFAULT_OPENAI_BASE = "https://api.openai.com/v1"
DEFAULT_ANTHROPIC_BASE = "https://api.anthropic.com/v1"
ANTHROPIC_API_VERSION = "2023-06-01"

_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL | re.IGNORECASE)


def _strip_code_fences(text: str) -> str:
    raw = (text or "").strip()
    if not raw:
        return ""
    m = _CODE_FENCE_RE.match(raw)
    if m:
        return m.group(1).strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        if len(lines) >= 2 and lines[-1].strip().startswith("```"):
            return "\n".join(lines[1:-1]).strip()
        if lines:
            return "\n".join(lines[1:]).strip()
    return raw


def _loads_json_relaxed(text: str) -> Any:
    cleaned = _strip_code_fences(text)
    if not cleaned:
        raise ValueError("Empty JSON text response")
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        first_brace = cleaned.find("{")
        last_brace = cleaned.rfind("}")
        if first_brace != -1 and last_brace > first_brace:
            return json.loads(cleaned[first_brace : last_brace + 1])
        first_bracket = cleaned.find("[")
        last_bracket = cleaned.rfind("]")
        if first_bracket != -1 and last_bracket > first_bracket:
            return json.loads(cleaned[first_bracket : last_bracket + 1])
        raise


def _extract_openai_text(raw: dict[str, Any]) -> str:
    choices = raw.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    msg = first.get("message")
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [
                str(item.get("text", ""))
                for item in content
                if isinstance(item, dict) and item.get("text")
            ]
            return "\n".join(parts)
    if isinstance(first.get("text"), str):
        return str(first["text"])
    return ""


def _extract_anthropic_text(raw: dict[str, Any]) -> str:
    content = raw.get("content")
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(parts)


def _extract_gemini_text(raw: dict[str, Any]) -> str:
    cands = raw.get("candidates")
    if not isinstance(cands, list) or not cands:
        return ""
    first = cands[0]
    if not isinstance(first, dict):
        return ""
    content = first.get("content")
    parts = content.get("parts", []) if isinstance(content, dict) else []
    texts: list[str] = []
    for part in parts:
        if isinstance(part, dict) and not part.get("thought") and isinstance(part.get("text"), str):
            texts.append(part["text"])
    return "\n".join(texts)


async def _post_json_with_headers(
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
    timeout_s: float,
    http_post: HttpPostFn | None = None,
) -> dict[str, Any]:
    post_fn = http_post or _default_http_post
    if inspect.iscoroutinefunction(post_fn):
        res = await asyncio.wait_for(post_fn(url, body, headers, timeout_s), timeout=timeout_s)
    else:
        res = await asyncio.wait_for(
            asyncio.to_thread(post_fn, url, body, headers, timeout_s),
            timeout=timeout_s,
        )
        if inspect.isawaitable(res):
            res = await asyncio.wait_for(res, timeout=timeout_s)
    if not isinstance(res, dict):
        raise ValueError("Provider endpoint returned non-dict JSON")
    return res


def _is_http_400_mentioning(exc: BaseException, keywords: tuple[str, ...]) -> bool:
    if not isinstance(exc, urllib.error.HTTPError) or int(getattr(exc, "code", 0) or 0) != 400:
        return False
    _, _, detail = _classify_provider_error(exc)
    low = detail.lower()
    return any(kw in low for kw in keywords)


def _parse_structured_answers(
    parsed: Any,
    questions: Sequence[DecisionQuestion],
    via_label: str,
    heuristic: OfflineHeuristicDecider,
    context_text: str,
) -> list[DecisionAnswer]:
    by_name: dict[str, dict[str, Any]] = {}
    items: list[dict[str, Any]] | None = None

    if isinstance(parsed, dict):
        for key in ("answers", "decisions", "results"):
            val = parsed.get(key)
            if isinstance(val, dict):
                for k, v in val.items():
                    if isinstance(v, dict):
                        by_name[str(k)] = v
                break
            if isinstance(val, list):
                items = [x for x in val if isinstance(x, dict)]
                break
        if not by_name and items is None and ("probability" in parsed or "choice" in parsed or "name" in parsed):
            items = [parsed]
    elif isinstance(parsed, list):
        items = [x for x in parsed if isinstance(x, dict)]

    if not by_name and items is None:
        raise ValueError("Missing answers in structured decision response")

    if items is not None:
        for idx, item in enumerate(items):
            name = str(item.get("name") or (questions[idx].name if idx < len(questions) else ""))
            if name:
                by_name[name] = item

    out: list[DecisionAnswer] = []
    for q in questions:
        item = by_name.get(q.name)
        if item is None:
            out.append(heuristic.decide_one(q, context_text=context_text))
            continue

        choice = str(item.get("choice", "") or "").strip()
        if q.kind == "choice" and q.options:
            choice = _normalize_choice_value(choice, q.options)
        raw_prob: Any = None
        for p_key in ("probability", "noul", "prob", "p"):
            if p_key in item and item[p_key] is not None:
                raw_prob = item[p_key]
                break
        if raw_prob is None and choice and isinstance(item.get("probabilities"), dict):
            raw_prob = item["probabilities"].get(choice)
        if raw_prob is None and "confidence" in item and item["confidence"] is not None:
            raw_prob = item["confidence"]
        if raw_prob is None:
            raw_prob = 0.5
        prob = _clamp_prob(float(raw_prob))

        if q.kind == "yes_no" and not choice:
            choice = "yes" if prob >= 0.5 else "no"

        reason = str(item.get("reason", "") or "")
        out.append(
            DecisionAnswer(
                name=q.name,
                probability=prob,
                choice=choice,
                reason=reason,
                via=via_label,
            )
        )
    return out


def _map_location_result(
    loc: dict[str, Any] | None,
    target_query: str,
    frame: Frame,
    frame_w: int,
    frame_h: int,
    full_screen_size: tuple[int, int] | None,
    provider: str,
    model: str,
    t0: float,
) -> tuple[tuple[int, int] | None, dict[str, Any]]:
    if not loc or not bool(loc.get("found")):
        return (
            None,
            {
                "status": "not_found",
                "reason": "model_reported_not_found" if loc else "parse_error",
                "provider": provider,
                "model": model,
                "http_status": 200,
                "detail": f"target={target_query!r} not found" if loc else "missing location JSON in response",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            },
        )

    nx = loc.get("x")
    ny = loc.get("y")
    if (
        isinstance(nx, bool)
        or isinstance(ny, bool)
        or not isinstance(nx, (int, float))
        or not isinstance(ny, (int, float))
    ):
        return (
            None,
            {
                "status": "error",
                "reason": "parse_error",
                "provider": provider,
                "model": model,
                "http_status": 200,
                "detail": f"non-numeric coordinates: x={nx!r}, y={ny!r}",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            },
        )

    fx = float(nx)
    fy = float(ny)
    if 0.0 < fx < 1.0 and 0.0 < fy < 1.0:
        fx *= 1000.0
        fy *= 1000.0

    px, py = BBoxPx.point_from_norm1000(fx, fy, frame_w, frame_h)
    if frame.crop_box is not None:
        px += frame.crop_box.x
        py += frame.crop_box.y

    if full_screen_size is not None:
        sw, sh = full_screen_size
        if sw > 0 and sh > 0:
            px = min(sw - 1, max(0, px))
            py = min(sh - 1, max(0, py))

    return (
        (px, py),
        {
            "status": "ok",
            "reason": "ok",
            "provider": provider,
            "model": model,
            "http_status": 200,
            "detail": f"located ({px}, {py})",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        },
    )


class OpenAICompatibleDecisionClient:
    """Decision client for OpenAI, OpenRouter, Groq, Ollama, vLLM, LM Studio, and OpenAI-compatible servers."""

    def __init__(
        self,
        api_key: str = "",
        model: str = "gpt-4o-mini",
        base_url: str = DEFAULT_OPENAI_BASE,
        provider: str = "openai",
        media_resolution: str = "low",
        use_logprobs: bool = True,
        keyless_allowed: bool | None = None,
        extra_headers: dict[str, str] | None = None,
        http_post: HttpPostFn | None = None,
        heuristic: OfflineHeuristicDecider | None = None,
        api_key_provider: Callable[[], str | None] | None = None,
    ) -> None:
        self._api_key = api_key
        self._api_key_provider = api_key_provider
        self.model = model
        self.base_url = (base_url or DEFAULT_OPENAI_BASE).rstrip("/")
        self.provider = provider or "openai"
        self.media_resolution = (media_resolution or "low").strip().lower()
        self.use_logprobs = bool(use_logprobs)
        self.keyless_allowed = (
            bool(keyless_allowed)
            if keyless_allowed is not None
            else (self.provider in {"ollama", "vllm", "lmstudio"} or is_loopback_url(self.base_url))
        )
        self.extra_headers = dict(extra_headers or {})
        self._http_post = http_post
        self._heuristic = heuristic or OfflineHeuristicDecider()
        self._logprobs_supported = True
        self.last_diagnostic: dict[str, Any] = {
            "status": "idle",
            "reason": "",
            "provider": self.provider,
            "model": self.model,
            "used_model": "",
            "http_status": None,
            "detail": "",
            "latency_ms": 0.0,
        }

    def _resolve_api_key(self) -> str:
        if self._api_key_provider is not None:
            try:
                val = self._api_key_provider()
                if val and val.strip():
                    return val.strip()
            except Exception:
                pass
        return (self._api_key or "").strip()

    def _build_headers(self, api_key: str) -> dict[str, str]:
        headers = dict(self.extra_headers)
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def _build_user_content(self, prompt_text: str, frames: Sequence[Frame]) -> str | list[dict[str, Any]]:
        if not frames:
            return prompt_text
        blocks: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
        for frame in frames:
            blocks.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{frame.mime_type};base64,{frame.b64()}",
                        "detail": self.media_resolution,
                    },
                }
            )
        return blocks

    def _extract_logprobs_answer(
        self,
        raw: dict[str, Any],
        question: DecisionQuestion,
    ) -> DecisionAnswer | None:
        choices = raw.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return None
        c0 = choices[0]
        lp_obj = c0.get("logprobs")
        lp_content = lp_obj.get("content") if isinstance(lp_obj, dict) else None
        if isinstance(lp_content, list) and lp_content and isinstance(lp_content[0], dict):
            first_tok = lp_content[0]
            top_lps = first_tok.get("top_logprobs")
            entries = (
                [e for e in top_lps if isinstance(e, dict)]
                if isinstance(top_lps, list) and top_lps
                else [first_tok]
            )
            p_yes_mass = 0.0
            p_no_mass = 0.0
            for entry in entries:
                tok = str(entry.get("token", "")).strip().upper()
                lp_val = entry.get("logprob")
                if not tok or not isinstance(lp_val, (int, float)) or isinstance(lp_val, bool):
                    continue
                mass = math.exp(float(lp_val))
                if tok.startswith(("YES", "Y", "TRUE")):
                    p_yes_mass += mass
                elif tok.startswith(("NO", "N", "FALSE")):
                    p_no_mass += mass
            total = p_yes_mass + p_no_mass
            if total > 0.0:
                prob = _clamp_prob(p_yes_mass / total)
                choice = ("yes" if prob >= 0.5 else "no") if question.kind == "yes_no" else ""
                return DecisionAnswer(
                    name=question.name,
                    probability=prob,
                    choice=choice,
                    reason=f"logprobs p_yes={prob:.3f}",
                    via=f"{self.provider}:{self.model}",
                )

        # Endpoint omitted logprobs -> disable logprobs fast path and map text if clear YES/NO
        self._logprobs_supported = False
        txt = _extract_openai_text(raw).strip().upper()
        if txt.startswith(("YES", "Y", "TRUE")):
            prob = 0.92
            choice = "yes" if question.kind == "yes_no" else ""
            return DecisionAnswer(
                name=question.name,
                probability=prob,
                choice=choice,
                reason="binary text reply without logprobs (YES)",
                via=f"{self.provider}:{self.model}",
            )
        if txt.startswith(("NO", "N", "FALSE")):
            prob = 0.08
            choice = "no" if question.kind == "yes_no" else ""
            return DecisionAnswer(
                name=question.name,
                probability=prob,
                choice=choice,
                reason="binary text reply without logprobs (NO)",
                via=f"{self.provider}:{self.model}",
            )
        return None

    async def _run_batch_json(
        self,
        url: str,
        headers: dict[str, str],
        questions: Sequence[DecisionQuestion],
        frames: Sequence[Frame],
        context_text: str,
        timeout_s: float,
    ) -> list[DecisionAnswer]:
        q_spec = [
            {
                "name": q.name,
                "kind": q.kind,
                "prompt": q.prompt,
                "options": list(q.options),
            }
            for q in questions
        ]
        prompt = (
            (f"Context: {context_text}\n" if context_text else "")
            + "Answer all decision questions accurately as JSON only: "
            + '{"answers":[{"name":"...","probability":0.0,"choice":"...","reason":"..."}]}.\n'
            + f"Questions: {json.dumps(q_spec, ensure_ascii=False)}"
        )
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": "You are SkyGravity's fast UI decision classifier. Reply with valid JSON only.",
                },
                {
                    "role": "user",
                    "content": self._build_user_content(prompt, frames),
                },
            ],
            "temperature": 0.0,
            "max_tokens": 256,
            "response_format": {"type": "json_object"},
        }
        try:
            raw = await _post_json_with_headers(url, body, headers, timeout_s, self._http_post)
        except Exception as exc:
            if _is_http_400_mentioning(exc, ("response_format", "json_object", "structured")):
                body.pop("response_format", None)
                raw = await _post_json_with_headers(url, body, headers, timeout_s, self._http_post)
            else:
                raise

        if "answers" in raw or "decisions" in raw or "results" in raw:
            parsed: Any = raw
        else:
            parsed = _loads_json_relaxed(_extract_openai_text(raw))

        return _parse_structured_answers(
            parsed,
            questions,
            via_label=f"{self.provider}:{self.model}",
            heuristic=self._heuristic,
            context_text=context_text,
        )

    async def decide(
        self,
        questions: Sequence[DecisionQuestion],
        frames: Sequence[Frame] = (),
        context_text: str = "",
        timeout_s: float = 1.5,
    ) -> list[DecisionAnswer]:
        if not questions:
            return []

        t0 = time.perf_counter()
        api_key = self._resolve_api_key()
        if not api_key and not self.keyless_allowed and self._http_post is None:
            self.last_diagnostic = {
                "status": "skipped",
                "reason": "api_key_missing",
                "provider": self.provider,
                "model": self.model,
                "used_model": "offline_heuristic",
                "http_status": None,
                "detail": f"API key is not configured for provider {self.provider!r}",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return self._heuristic.decide(questions, context_text=context_text)

        url = f"{self.base_url}/chat/completions"
        headers = self._build_headers(api_key)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.05, float(timeout_s))

        try:
            if (
                self.use_logprobs
                and self._logprobs_supported
                and len(questions) == 1
                and questions[0].kind in {"yes_no", "risk_score"}
            ):
                q0 = questions[0]
                lp_prompt = (f"Context: {context_text}\n" if context_text else "") + q0.prompt
                lp_body: dict[str, Any] = {
                    "model": self.model,
                    "messages": [
                        {
                            "role": "system",
                            "content": "You are a fast calibrated binary classifier. Reply with a single word only: YES or NO.",
                        },
                        {
                            "role": "user",
                            "content": self._build_user_content(lp_prompt, frames),
                        },
                    ],
                    "max_tokens": 2,
                    "temperature": 0.0,
                    "logprobs": True,
                    "top_logprobs": 5,
                }
                try:
                    raw = await _post_json_with_headers(
                        url,
                        lp_body,
                        headers,
                        max(0.05, deadline - loop.time()),
                        self._http_post,
                    )
                    lp_ans = self._extract_logprobs_answer(raw, q0)
                    if lp_ans is not None:
                        self.last_diagnostic = {
                            "status": "ok",
                            "reason": "ok",
                            "provider": self.provider,
                            "model": self.model,
                            "used_model": self.model,
                            "http_status": 200,
                            "detail": "",
                            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                        }
                        return [lp_ans]
                except Exception as lp_exc:
                    if _is_http_400_mentioning(lp_exc, ("logprobs", "top_logprobs")):
                        self._logprobs_supported = False
                    else:
                        raise

            remaining = max(0.05, deadline - loop.time())
            answers = await self._run_batch_json(
                url,
                headers,
                questions,
                frames,
                context_text,
                remaining,
            )
            self.last_diagnostic = {
                "status": "ok",
                "reason": "ok",
                "provider": self.provider,
                "model": self.model,
                "used_model": self.model,
                "http_status": 200,
                "detail": "",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return answers
        except Exception as exc:
            reason, http_status, detail = _classify_provider_error(exc)
            self.last_diagnostic = {
                "status": "fallback_heuristic",
                "reason": reason,
                "provider": self.provider,
                "model": self.model,
                "used_model": "offline_heuristic",
                "http_status": http_status,
                "detail": detail,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return self._heuristic.decide(questions, context_text=context_text)


class AnthropicDecisionClient:
    """Decision client for Anthropic Messages API (`/v1/messages`) with fail-closed fallback."""

    def __init__(
        self,
        api_key: str = "",
        model: str = "claude-haiku-4-5",
        base_url: str = DEFAULT_ANTHROPIC_BASE,
        provider: str = "anthropic",
        media_resolution: str = "low",
        extra_headers: dict[str, str] | None = None,
        http_post: HttpPostFn | None = None,
        heuristic: OfflineHeuristicDecider | None = None,
        api_key_provider: Callable[[], str | None] | None = None,
    ) -> None:
        self._api_key = api_key
        self._api_key_provider = api_key_provider
        self.model = model
        self.base_url = (base_url or DEFAULT_ANTHROPIC_BASE).rstrip("/")
        self.provider = provider or "anthropic"
        self.media_resolution = (media_resolution or "low").strip().lower()
        self.extra_headers = dict(extra_headers or {})
        self._http_post = http_post
        self._heuristic = heuristic or OfflineHeuristicDecider()
        self.last_diagnostic: dict[str, Any] = {
            "status": "idle",
            "reason": "",
            "provider": self.provider,
            "model": self.model,
            "used_model": "",
            "http_status": None,
            "detail": "",
            "latency_ms": 0.0,
        }

    def _resolve_api_key(self) -> str:
        if self._api_key_provider is not None:
            try:
                val = self._api_key_provider()
                if val and val.strip():
                    return val.strip()
            except Exception:
                pass
        return (self._api_key or "").strip()

    async def decide(
        self,
        questions: Sequence[DecisionQuestion],
        frames: Sequence[Frame] = (),
        context_text: str = "",
        timeout_s: float = 1.5,
    ) -> list[DecisionAnswer]:
        if not questions:
            return []

        t0 = time.perf_counter()
        api_key = self._resolve_api_key()
        if not api_key and self._http_post is None:
            self.last_diagnostic = {
                "status": "skipped",
                "reason": "api_key_missing",
                "provider": self.provider,
                "model": self.model,
                "used_model": "offline_heuristic",
                "http_status": None,
                "detail": "ANTHROPIC_API_KEY is not configured",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return self._heuristic.decide(questions, context_text=context_text)

        q_spec = [
            {
                "name": q.name,
                "kind": q.kind,
                "prompt": q.prompt,
                "options": list(q.options),
            }
            for q in questions
        ]
        blocks: list[dict[str, Any]] = []
        for frame in frames:
            blocks.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": frame.mime_type,
                        "data": frame.b64(),
                    },
                }
            )
        prompt = (
            (f"Context: {context_text}\n" if context_text else "")
            + "Answer all decision questions accurately as JSON only: "
            + '{"answers":[{"name":"...","probability":0.0,"choice":"...","reason":"..."}]}.\n'
            + f"Questions: {json.dumps(q_spec, ensure_ascii=False)}"
        )
        blocks.append({"type": "text", "text": prompt})

        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": 256,
            "temperature": 0.0,
            "system": "You are SkyGravity's fast UI decision classifier. Reply with valid JSON only.",
            "messages": [{"role": "user", "content": blocks}],
        }
        headers = {
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_API_VERSION,
            **self.extra_headers,
        }
        url = f"{self.base_url}/messages"

        try:
            raw = await _post_json_with_headers(url, body, headers, max(0.05, float(timeout_s)), self._http_post)
            if "answers" in raw or "decisions" in raw or "results" in raw:
                parsed: Any = raw
            else:
                parsed = _loads_json_relaxed(_extract_anthropic_text(raw))
            answers = _parse_structured_answers(
                parsed,
                questions,
                via_label=f"{self.provider}:{self.model}",
                heuristic=self._heuristic,
                context_text=context_text,
            )
            self.last_diagnostic = {
                "status": "ok",
                "reason": "ok",
                "provider": self.provider,
                "model": self.model,
                "used_model": self.model,
                "http_status": 200,
                "detail": "",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return answers
        except Exception as exc:
            reason, http_status, detail = _classify_provider_error(exc)
            self.last_diagnostic = {
                "status": "fallback_heuristic",
                "reason": reason,
                "provider": self.provider,
                "model": self.model,
                "used_model": "offline_heuristic",
                "http_status": http_status,
                "detail": detail,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return self._heuristic.decide(questions, context_text=context_text)


class OpenAICompatibleVisionGrounder:
    """0..1000 normalized visual grounder for OpenAI-compatible multimodal endpoints."""

    def __init__(
        self,
        api_key: str = "",
        model: str = "gpt-4o-mini",
        base_url: str = DEFAULT_OPENAI_BASE,
        provider: str = "openai",
        media_resolution: str = "high",
        keyless_allowed: bool | None = None,
        extra_headers: dict[str, str] | None = None,
        http_post: HttpPostFn | None = None,
        timeout_s: float = 4.0,
        api_key_provider: Callable[[], str | None] | None = None,
    ) -> None:
        self._api_key = api_key
        self._api_key_provider = api_key_provider
        self.model = model
        self.base_url = (base_url or DEFAULT_OPENAI_BASE).rstrip("/")
        self.provider = provider or "openai"
        self.media_resolution = (media_resolution or "high").strip().lower()
        self.keyless_allowed = (
            bool(keyless_allowed)
            if keyless_allowed is not None
            else (self.provider in {"ollama", "vllm", "lmstudio"} or is_loopback_url(self.base_url))
        )
        self.extra_headers = dict(extra_headers or {})
        self._http_post = http_post
        self.timeout_s = float(timeout_s)
        self.last_diagnostic: dict[str, Any] = {
            "status": "idle",
            "reason": "",
            "provider": self.provider,
            "model": self.model,
            "http_status": None,
            "detail": "",
            "latency_ms": 0.0,
        }

    def _resolve_api_key(self) -> str:
        if self._api_key_provider is not None:
            try:
                val = self._api_key_provider()
                if val and val.strip():
                    return val.strip()
            except Exception:
                pass
        return (self._api_key or "").strip()

    async def locate(
        self,
        target_query: str,
        frame: Frame,
        full_screen_size: tuple[int, int] | None = None,
    ) -> tuple[int, int] | None:
        t0 = time.perf_counter()
        query = (target_query or "").strip()
        if not query or not frame.jpeg_bytes:
            self.last_diagnostic = {
                "status": "skipped",
                "reason": "empty_query_or_frame",
                "provider": self.provider,
                "model": self.model,
                "http_status": None,
                "detail": "target_query or frame image is empty",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return None

        api_key = self._resolve_api_key()
        if not api_key and not self.keyless_allowed and self._http_post is None:
            self.last_diagnostic = {
                "status": "skipped",
                "reason": "api_key_missing",
                "provider": self.provider,
                "model": self.model,
                "http_status": None,
                "detail": f"API key is not configured for provider {self.provider!r}",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return None

        frame_w = frame.width if frame.width > 0 else (frame.crop_box.w if frame.crop_box else 0)
        frame_h = frame.height if frame.height > 0 else (frame.crop_box.h if frame.crop_box else 0)
        if frame_w <= 0 or frame_h <= 0:
            self.last_diagnostic = {
                "status": "skipped",
                "reason": "invalid_frame_size",
                "provider": self.provider,
                "model": self.model,
                "http_status": None,
                "detail": f"invalid frame dimensions {frame_w}x{frame_h}",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return None

        prompt = (
            "Locate the center of the UI element matching the target description on a "
            "0 to 1000 normalized coordinate grid (top-left is x=0,y=0; bottom-right is x=1000,y=1000). "
            'Return JSON only matching {"found": true, "x": <int 0..1000>, "y": <int 0..1000>}. '
            'If the element is not visible in the image, return {"found": false, "x": 0, "y": 0}.\n'
            f"Target: {query}"
        )
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{frame.mime_type};base64,{frame.b64()}",
                                "detail": self.media_resolution,
                            },
                        },
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
            "temperature": 0.0,
            "max_tokens": 128,
            "response_format": {"type": "json_object"},
        }
        headers = dict(self.extra_headers)
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        url = f"{self.base_url}/chat/completions"

        try:
            try:
                raw = await _post_json_with_headers(url, body, headers, self.timeout_s, self._http_post)
            except Exception as exc:
                if _is_http_400_mentioning(exc, ("response_format", "json_object", "structured")):
                    body.pop("response_format", None)
                    raw = await _post_json_with_headers(url, body, headers, self.timeout_s, self._http_post)
                else:
                    raise
        except Exception as exc:
            reason, http_status, detail = _classify_provider_error(exc)
            self.last_diagnostic = {
                "status": "error",
                "reason": reason,
                "provider": self.provider,
                "model": self.model,
                "http_status": http_status,
                "detail": detail,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return None

        loc: dict[str, Any] | None = None
        if "found" in raw:
            loc = raw
        else:
            txt = _extract_openai_text(raw)
            if txt:
                try:
                    parsed = _loads_json_relaxed(txt)
                    if isinstance(parsed, dict):
                        loc = parsed
                except Exception:
                    loc = None

        pt, diag = _map_location_result(
            loc,
            query,
            frame,
            frame_w,
            frame_h,
            full_screen_size,
            self.provider,
            self.model,
            t0,
        )
        self.last_diagnostic = diag
        return pt


class AnthropicVisionGrounder:
    """0..1000 normalized visual grounder for Anthropic Messages API (`/v1/messages`)."""

    def __init__(
        self,
        api_key: str = "",
        model: str = "claude-haiku-4-5",
        base_url: str = DEFAULT_ANTHROPIC_BASE,
        provider: str = "anthropic",
        extra_headers: dict[str, str] | None = None,
        http_post: HttpPostFn | None = None,
        timeout_s: float = 4.0,
        api_key_provider: Callable[[], str | None] | None = None,
    ) -> None:
        self._api_key = api_key
        self._api_key_provider = api_key_provider
        self.model = model
        self.base_url = (base_url or DEFAULT_ANTHROPIC_BASE).rstrip("/")
        self.provider = provider or "anthropic"
        self.extra_headers = dict(extra_headers or {})
        self._http_post = http_post
        self.timeout_s = float(timeout_s)
        self.last_diagnostic: dict[str, Any] = {
            "status": "idle",
            "reason": "",
            "provider": self.provider,
            "model": self.model,
            "http_status": None,
            "detail": "",
            "latency_ms": 0.0,
        }

    def _resolve_api_key(self) -> str:
        if self._api_key_provider is not None:
            try:
                val = self._api_key_provider()
                if val and val.strip():
                    return val.strip()
            except Exception:
                pass
        return (self._api_key or "").strip()

    async def locate(
        self,
        target_query: str,
        frame: Frame,
        full_screen_size: tuple[int, int] | None = None,
    ) -> tuple[int, int] | None:
        t0 = time.perf_counter()
        query = (target_query or "").strip()
        if not query or not frame.jpeg_bytes:
            self.last_diagnostic = {
                "status": "skipped",
                "reason": "empty_query_or_frame",
                "provider": self.provider,
                "model": self.model,
                "http_status": None,
                "detail": "target_query or frame image is empty",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return None

        api_key = self._resolve_api_key()
        if not api_key and self._http_post is None:
            self.last_diagnostic = {
                "status": "skipped",
                "reason": "api_key_missing",
                "provider": self.provider,
                "model": self.model,
                "http_status": None,
                "detail": "ANTHROPIC_API_KEY is not configured",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return None

        frame_w = frame.width if frame.width > 0 else (frame.crop_box.w if frame.crop_box else 0)
        frame_h = frame.height if frame.height > 0 else (frame.crop_box.h if frame.crop_box else 0)
        if frame_w <= 0 or frame_h <= 0:
            self.last_diagnostic = {
                "status": "skipped",
                "reason": "invalid_frame_size",
                "provider": self.provider,
                "model": self.model,
                "http_status": None,
                "detail": f"invalid frame dimensions {frame_w}x{frame_h}",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return None

        prompt = (
            "Locate the center of the UI element matching the target description on a "
            "0 to 1000 normalized coordinate grid (top-left is x=0,y=0; bottom-right is x=1000,y=1000). "
            'Return JSON only matching {"found": true, "x": <int 0..1000>, "y": <int 0..1000>}. '
            'If the element is not visible in the image, return {"found": false, "x": 0, "y": 0}.\n'
            f"Target: {query}"
        )
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": 128,
            "temperature": 0.0,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": frame.mime_type,
                                "data": frame.b64(),
                            },
                        },
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
        }
        headers = {
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_API_VERSION,
            **self.extra_headers,
        }
        url = f"{self.base_url}/messages"

        try:
            raw = await _post_json_with_headers(url, body, headers, self.timeout_s, self._http_post)
        except Exception as exc:
            reason, http_status, detail = _classify_provider_error(exc)
            self.last_diagnostic = {
                "status": "error",
                "reason": reason,
                "provider": self.provider,
                "model": self.model,
                "http_status": http_status,
                "detail": detail,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return None

        loc: dict[str, Any] | None = None
        if "found" in raw:
            loc = raw
        else:
            txt = _extract_anthropic_text(raw)
            if txt:
                try:
                    parsed = _loads_json_relaxed(txt)
                    if isinstance(parsed, dict):
                        loc = parsed
                except Exception:
                    loc = None

        pt, diag = _map_location_result(
            loc,
            query,
            frame,
            frame_w,
            frame_h,
            full_screen_size,
            self.provider,
            self.model,
            t0,
        )
        self.last_diagnostic = diag
        return pt


_PLANNER_SYSTEM_PROMPT = (
    "You are SkyGravity's turn-based UI action planner. "
    "Use the provided UI Scene Graph JSON (stable #id elements), open browser tabs (when present), and recent SceneDeltas to achieve the user's goal. "
    "Valid DSL command lines:\n"
    '  fill #id "text"\n'
    '  type "text"\n'
    "  click #id\n"
    "  double #id\n"
    "  focus #id\n"
    "  press KeyName\n"
    "  scroll dx dy\n"
    '  navigate "https://..."\n'
    '  new_tab "https://..."\n'
    '  new_tab --bg "https://..."\n'
    '  switch_tab tab_id | @"title/url query"\n'
    "  close_tab [tab_id]\n"
    "  list_tabs\n"
    '  open_app "AppName"\n'
    '  click @"semantic label"\n'
    "Prefer #id targets from the Scene Graph. "
    "Return ONLY valid JSON matching:\n"
    '{"done": false, "summary": "...", "lines": ["..."], "need_image": false}'
)


class ChatPlannerClient:
    """Turn-based Main Planner for `--goal` across Gemini, OpenAI-compatible, and Anthropic endpoints."""

    def __init__(
        self,
        protocol: str = "gemini",
        api_key: str = "",
        model: str = "gemini-4-hydrogen",
        base_url: str = "",
        provider: str = "",
        keyless_allowed: bool | None = None,
        extra_headers: dict[str, str] | None = None,
        http_post: HttpPostFn | None = None,
        timeout_s: float = 20.0,
        api_key_provider: Callable[[], str | None] | None = None,
    ) -> None:
        self.protocol = (protocol or "gemini").strip().lower()
        self._api_key = api_key
        self._api_key_provider = api_key_provider
        self.model = model
        default_base = (
            DEFAULT_GEMINI_BASE
            if self.protocol == "gemini"
            else (DEFAULT_ANTHROPIC_BASE if self.protocol == "anthropic" else DEFAULT_OPENAI_BASE)
        )
        self.base_url = (base_url or default_base).rstrip("/") if self.protocol != "offline" else ""
        self.provider = provider or self.protocol
        self.keyless_allowed = (
            bool(keyless_allowed)
            if keyless_allowed is not None
            else (
                self.protocol == "offline"
                or self.provider in {"ollama", "vllm", "lmstudio"}
                or is_loopback_url(self.base_url)
            )
        )
        self.extra_headers = dict(extra_headers or {})
        self._http_post = http_post
        self.timeout_s = float(timeout_s)
        self.last_diagnostic: dict[str, Any] = {
            "status": "idle",
            "reason": "",
            "provider": self.provider,
            "protocol": self.protocol,
            "model": self.model,
            "http_status": None,
            "detail": "",
            "latency_ms": 0.0,
        }

    def _resolve_api_key(self) -> str:
        if self._api_key_provider is not None:
            try:
                val = self._api_key_provider()
                if val and val.strip():
                    return val.strip()
            except Exception:
                pass
        return (self._api_key or "").strip()

    @staticmethod
    def _build_scene_prompt(
        goal: str,
        observation: Observation,
        recent_deltas: Sequence[SceneDelta],
        step_history: Sequence[str],
        tabs: Sequence[Mapping[str, Any]] = (),
        triage: Mapping[str, Any] | None = None,
    ) -> str:
        scene_obj: dict[str, Any] = {
            "rev": observation.scene_revision,
            "app": observation.app_name,
            "window": observation.window_title,
            "focused": observation.focused_id,
            "screen": [observation.screen_width, observation.screen_height],
            "nodes": observation.nodes,
        }
        if observation.tab_id:
            scene_obj["tab_id"] = observation.tab_id
        deltas_obj = [d.to_wire_dict() for d in list(recent_deltas)[-5:]]
        history_list = [str(h) for h in list(step_history)[-10:]]
        parts = [
            f"Goal: {goal}",
            f"SceneGraph: {json.dumps(scene_obj, ensure_ascii=False, separators=(',', ':'))}",
        ]
        if tabs:
            compact_tabs = [
                {
                    "tab_id": t.get("tab_id", ""),
                    "title": t.get("title", ""),
                    "url": t.get("url", ""),
                    "active": bool(t.get("active", False)),
                }
                for t in list(tabs)[:20]
            ]
            parts.append(f"OpenTabs: {json.dumps(compact_tabs, ensure_ascii=False, separators=(',', ':'))}")
        if isinstance(triage, Mapping) and triage:
            compact_triage = {
                "execution_mode": triage.get("execution_mode", "single_tab"),
                "recommended_agents": int(triage.get("recommended_agents", 1) or 1),
                "has_side_effects": bool(triage.get("has_side_effects", False)),
                "side_effect_policy": triage.get("side_effect_policy", "read_only_ok"),
                "needs_visual_check": bool(triage.get("needs_visual_check", False)),
            }
            parts.append(f"TriageHint: {json.dumps(compact_triage, ensure_ascii=False, separators=(',', ':'))}")
        parts.append(f"RecentDeltas: {json.dumps(deltas_obj, ensure_ascii=False, separators=(',', ':'))}")
        parts.append(f"StepHistory: {json.dumps(history_list, ensure_ascii=False, separators=(',', ':'))}")
        parts.append('Return JSON: {"done": bool, "summary": str, "lines": [str, ...], "need_image": bool}.')
        return "\n".join(parts)

    async def plan_step(
        self,
        goal: str,
        observation: Observation,
        recent_deltas: Sequence[SceneDelta] = (),
        step_history: Sequence[str] = (),
        timeout_s: float | None = None,
        tabs: Sequence[Mapping[str, Any]] = (),
        triage: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        eff_timeout = max(0.1, float(timeout_s if timeout_s is not None else self.timeout_s))
        image_bytes_sent = len(observation.frame.jpeg_bytes) if observation.frame is not None else 0

        if self.protocol == "offline":
            self.last_diagnostic = {
                "status": "error",
                "reason": "offline_planner_unsupported",
                "provider": self.provider,
                "protocol": self.protocol,
                "model": self.model,
                "http_status": None,
                "detail": "Offline heuristic mode cannot plan multi-step --goal turns.",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return {
                "done": False,
                "summary": "Offline planner cannot plan autonomous --goal steps.",
                "lines": [],
                "need_image": False,
                "error": "offline_planner_unsupported",
                "image_bytes_sent": image_bytes_sent,
            }

        api_key = self._resolve_api_key()
        if not api_key and not self.keyless_allowed and self._http_post is None:
            self.last_diagnostic = {
                "status": "skipped",
                "reason": "api_key_missing",
                "provider": self.provider,
                "protocol": self.protocol,
                "model": self.model,
                "http_status": None,
                "detail": f"API key is not configured for planner provider {self.provider!r}",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return {
                "done": False,
                "summary": f"Missing API key for planner provider {self.provider!r}.",
                "lines": [],
                "need_image": False,
                "error": "api_key_missing",
                "image_bytes_sent": image_bytes_sent,
            }

        prompt = self._build_scene_prompt(
            goal,
            observation,
            recent_deltas,
            step_history,
            tabs=tabs,
            triage=triage,
        )
        frame = observation.frame

        try:
            if self.protocol == "gemini":
                clean_model = self.model[len("models/") :] if self.model.startswith("models/") else self.model
                url = f"{self.base_url}/models/{clean_model}:generateContent"
                headers = dict(self.extra_headers)
                if api_key:
                    headers["x-goog-api-key"] = api_key
                parts: list[dict[str, Any]] = []
                if frame is not None:
                    parts.append({"inlineData": {"mimeType": frame.mime_type, "data": frame.b64()}})
                parts.append({"text": f"{_PLANNER_SYSTEM_PROMPT}\n\n{prompt}"})
                body: dict[str, Any] = {
                    "contents": [{"role": "user", "parts": parts}],
                    "generationConfig": {
                        "responseMimeType": "application/json",
                        "temperature": 0.0,
                    },
                }
                raw = await _post_json_with_headers(url, body, headers, eff_timeout, self._http_post)
                if "lines" in raw or "done" in raw:
                    parsed: Any = raw
                else:
                    parsed = _loads_json_relaxed(_extract_gemini_text(raw))

            elif self.protocol == "anthropic":
                url = f"{self.base_url}/messages"
                headers = {
                    "x-api-key": api_key,
                    "anthropic-version": ANTHROPIC_API_VERSION,
                    **self.extra_headers,
                }
                blocks: list[dict[str, Any]] = []
                if frame is not None:
                    blocks.append(
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": frame.mime_type,
                                "data": frame.b64(),
                            },
                        }
                    )
                blocks.append({"type": "text", "text": prompt})
                body = {
                    "model": self.model,
                    "max_tokens": 512,
                    "temperature": 0.0,
                    "system": _PLANNER_SYSTEM_PROMPT,
                    "messages": [{"role": "user", "content": blocks}],
                }
                raw = await _post_json_with_headers(url, body, headers, eff_timeout, self._http_post)
                if "lines" in raw or "done" in raw:
                    parsed = raw
                else:
                    parsed = _loads_json_relaxed(_extract_anthropic_text(raw))

            else:
                url = f"{self.base_url}/chat/completions"
                headers = dict(self.extra_headers)
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"
                if frame is not None:
                    user_content: str | list[dict[str, Any]] = [
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{frame.mime_type};base64,{frame.b64()}",
                                "detail": "low",
                            },
                        },
                        {"type": "text", "text": prompt},
                    ]
                else:
                    user_content = prompt
                body = {
                    "model": self.model,
                    "messages": [
                        {"role": "system", "content": _PLANNER_SYSTEM_PROMPT},
                        {"role": "user", "content": user_content},
                    ],
                    "temperature": 0.0,
                    "max_tokens": 512,
                    "response_format": {"type": "json_object"},
                }
                if self.provider == "openai" and self.model.startswith("gpt-6"):
                    body.pop("temperature")
                    body.pop("max_tokens")
                    body["max_completion_tokens"] = 2048
                    body["reasoning_effort"] = "low"
                try:
                    raw = await _post_json_with_headers(url, body, headers, eff_timeout, self._http_post)
                except Exception as exc:
                    if _is_http_400_mentioning(exc, ("response_format", "json_object", "structured")):
                        body.pop("response_format", None)
                        raw = await _post_json_with_headers(url, body, headers, eff_timeout, self._http_post)
                    else:
                        raise
                if "lines" in raw or "done" in raw:
                    parsed = raw
                else:
                    parsed = _loads_json_relaxed(_extract_openai_text(raw))

            if not isinstance(parsed, dict):
                raise ValueError("Planner response JSON must be an object")

            raw_lines = parsed.get("lines") or []
            if isinstance(raw_lines, str):
                lines = [ln.strip() for ln in raw_lines.splitlines() if ln.strip()]
            elif isinstance(raw_lines, list):
                lines = [str(ln).strip() for ln in raw_lines if str(ln).strip()]
            else:
                lines = []

            self.last_diagnostic = {
                "status": "ok",
                "reason": "ok",
                "provider": self.provider,
                "protocol": self.protocol,
                "model": self.model,
                "http_status": 200,
                "detail": "",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return {
                "done": bool(parsed.get("done", False)),
                "summary": str(parsed.get("summary", "") or ""),
                "lines": lines,
                "need_image": bool(parsed.get("need_image", False)),
                "image_bytes_sent": image_bytes_sent,
            }
        except Exception as exc:
            reason, http_status, detail = _classify_provider_error(exc)
            self.last_diagnostic = {
                "status": "error",
                "reason": reason,
                "provider": self.provider,
                "protocol": self.protocol,
                "model": self.model,
                "http_status": http_status,
                "detail": detail,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return {
                "done": False,
                "summary": f"Planner error ({reason}): {detail}",
                "lines": [],
                "need_image": False,
                "error": reason,
                "detail": detail,
                "image_bytes_sent": image_bytes_sent,
            }
