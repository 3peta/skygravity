"""Visual UI element grounder using Gemini 3.5 Flash-Lite / Gemini 4 Hydrogen."""

from __future__ import annotations

import asyncio
import inspect
import json
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from ..core.contracts import BBoxPx, Frame
from .decider import _classify_provider_error

DEFAULT_GROUNDER_MODEL = "gemini-3.5-flash-lite"
DEFAULT_GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"

HttpPostFn = Callable[[str, dict[str, Any], dict[str, str], float], Any]


def _default_http_post(
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
    timeout_s: float,
) -> dict[str, Any]:
    from ..drivers.proxy import build_urllib_opener

    data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    req_headers = {"Content-Type": "application/json", **headers}
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    opener = build_urllib_opener(url)
    try:
        with opener.open(req, timeout=max(0.1, float(timeout_s))) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw else {}
            return parsed if isinstance(parsed, dict) else {}
    except urllib.error.HTTPError as exc:
        try:
            exc._sky_error_body = exc.read().decode("utf-8", errors="replace")[:240]  # type: ignore[attr-defined]
        except Exception:
            pass
        raise


_LOCATE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "found": {"type": "boolean"},
        "x": {"type": "integer", "minimum": 0, "maximum": 1000},
        "y": {"type": "integer", "minimum": 0, "maximum": 1000},
    },
    "required": ["found", "x", "y"],
}


class GeminiVisionGrounder:
    """Fast 0..1000 normalized visual grounder with cropped ROI -> global pixel mapping."""

    def __init__(
        self,
        api_key: str = "",
        model: str = DEFAULT_GROUNDER_MODEL,
        base_url: str = DEFAULT_GEMINI_BASE,
        thinking_level: str = "low",
        http_post: HttpPostFn | None = None,
        timeout_s: float = 4.0,
        api_key_provider: Callable[[], str | None] | None = None,
    ) -> None:
        self._api_key = api_key
        self._api_key_provider = api_key_provider
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.thinking_level = thinking_level
        self._http_post = http_post
        self.timeout_s = float(timeout_s)
        self.last_diagnostic: dict[str, Any] = {
            "status": "idle",
            "reason": "",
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

    def build_request_payload(self, target_query: str, frame: Frame) -> dict[str, Any]:
        prompt = (
            "Locate the center of the UI element matching the target description on a "
            "0 to 1000 normalized coordinate grid (top-left is x=0,y=0; bottom-right is x=1000,y=1000). "
            'Return JSON matching {"found": bool, "x": int, "y": int}. '
            "If the element is not visible in the image, return {\"found\": false, \"x\": 0, \"y\": 0}.\n"
            f"Target: {target_query}"
        )
        gen_cfg: dict[str, Any] = {
            "responseMimeType": "application/json",
            "responseSchema": _LOCATE_RESPONSE_SCHEMA,
            "temperature": 0.0,
        }
        if self.thinking_level:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": self.thinking_level}

        return {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "inlineData": {
                                "mimeType": frame.mime_type,
                                "data": frame.b64(),
                            }
                        },
                        {"text": prompt},
                    ],
                }
            ],
            "generationConfig": gen_cfg,
        }

    async def _post_json(
        self,
        url: str,
        body: dict[str, Any],
        timeout_s: float,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {}
        api_key = self._resolve_api_key()
        if api_key:
            headers["x-goog-api-key"] = api_key
        post_fn = self._http_post or _default_http_post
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
            raise ValueError("Grounder endpoint returned non-dict JSON")
        return res

    @staticmethod
    def _extract_location_json(raw: dict[str, Any]) -> dict[str, Any] | None:
        if "found" in raw:
            return raw
        cands = raw.get("candidates")
        if not isinstance(cands, list) or not cands:
            return None
        first = cands[0]
        if not isinstance(first, dict):
            return None
        content = first.get("content", {})
        parts = content.get("parts", []) if isinstance(content, dict) else []
        for part in parts:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                try:
                    parsed = json.loads(part["text"])
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    return parsed
        return None

    async def locate(
        self,
        target_query: str,
        frame: Frame,
        full_screen_size: tuple[int, int] | None = None,
    ) -> tuple[int, int] | None:
        """Locate `target_query` in `frame` and return global screen pixel `(x, y)` or None."""
        t0 = time.perf_counter()
        query = (target_query or "").strip()
        if not query or not frame.jpeg_bytes:
            self.last_diagnostic = {
                "status": "skipped",
                "reason": "empty_query_or_frame",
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
                "model": self.model,
                "http_status": None,
                "detail": "GEMINI_API_KEY is not configured",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return None

        frame_w = frame.width if frame.width > 0 else (frame.crop_box.w if frame.crop_box else 0)
        frame_h = frame.height if frame.height > 0 else (frame.crop_box.h if frame.crop_box else 0)
        if frame_w <= 0 or frame_h <= 0:
            self.last_diagnostic = {
                "status": "skipped",
                "reason": "invalid_frame_size",
                "model": self.model,
                "http_status": None,
                "detail": f"invalid frame dimensions {frame_w}x{frame_h}",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return None

        url = f"{self.base_url}/models/{self.model}:generateContent"
        payload = self.build_request_payload(query, frame)
        try:
            raw = await self._post_json(url, payload, self.timeout_s)
        except Exception as exc:
            reason, http_status, detail = _classify_provider_error(exc)
            self.last_diagnostic = {
                "status": "error",
                "reason": reason,
                "model": self.model,
                "http_status": http_status,
                "detail": detail,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return None

        loc = self._extract_location_json(raw)
        if not loc or not bool(loc.get("found")):
            self.last_diagnostic = {
                "status": "not_found",
                "reason": "model_reported_not_found" if loc else "parse_error",
                "model": self.model,
                "http_status": 200,
                "detail": f"target={query!r} not found" if loc else "missing location JSON in response",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return None

        nx = loc.get("x")
        ny = loc.get("y")
        if not isinstance(nx, (int, float)) or not isinstance(ny, (int, float)):
            self.last_diagnostic = {
                "status": "error",
                "reason": "parse_error",
                "model": self.model,
                "http_status": 200,
                "detail": f"non-numeric coordinates: x={nx!r}, y={ny!r}",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return None

        px, py = BBoxPx.point_from_norm1000(float(nx), float(ny), frame_w, frame_h)
        if frame.crop_box is not None:
            px += frame.crop_box.x
            py += frame.crop_box.y

        if full_screen_size is not None:
            sw, sh = full_screen_size
            if sw > 0 and sh > 0:
                px = min(sw - 1, max(0, px))
                py = min(sh - 1, max(0, py))

        self.last_diagnostic = {
            "status": "ok",
            "reason": "ok",
            "model": self.model,
            "http_status": 200,
            "detail": f"located ({px}, {py})",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
        return (px, py)
