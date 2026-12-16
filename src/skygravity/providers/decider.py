"""Decision client (`gemini-decision-2` / `gemini-decision-1` + `OfflineHeuristicDecider`)."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import urllib.error
import urllib.request
from typing import Any, Callable, Sequence

from ..core.contracts import DecisionAnswer, DecisionQuestion, Frame

DEFAULT_DECIDER_MODEL = "gemini-decision-2"
DEFAULT_DECIDER_FALLBACK_MODEL = "gemini-3.5-flash-lite"
DEFAULT_GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"

_MEDIA_RESOLUTION_LEVELS: dict[str, str] = {
    "low": "MEDIA_RESOLUTION_LOW",
    "medium": "MEDIA_RESOLUTION_MEDIUM",
    "high": "MEDIA_RESOLUTION_HIGH",
}

_HIGH_RISK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(publish|send|submit|delete|remove|destroy|erase|wipe|format|uninstall|"
        r"pay|purchase|buy|checkout|transfer|wire|charge|confirm|approve|post|tweet|"
        r"merge|force[-_ ]?push|drop\s+table|rm\s+-rf|sudo)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"(公開|送信|削除|消去|破棄|購入|支払|決済|振込|送金|投稿|確定|承認|退会|解約|初期化)"
    ),
)

_SAFE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(focus|hover|move|scroll|read|view|inspect|search|find|circle|box|"
        r"label|step|clear|textbox|text\s*box|input\s+field|draft|note|notes|type\s+into)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"(フォーカス|移動|スクロール|閲覧|参照|検索|テキストボックス|入力欄|下書き|メモ|確認のみ)"
    ),
)

HttpPostFn = Callable[[str, dict[str, Any], dict[str, str], float], Any]


def _default_http_post(
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
    timeout_s: float,
) -> dict[str, Any]:
    data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    req_headers = {"Content-Type": "application/json", **headers}
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=max(0.1, float(timeout_s))) as resp:
        raw = resp.read().decode("utf-8")
        parsed = json.loads(raw) if raw else {}
        return parsed if isinstance(parsed, dict) else {}


def _clamp_prob(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _tokenize_for_choice(text: str) -> set[str]:
    lowered = text.lower().strip()
    words = set(re.findall(r"[a-z0-9_]+", lowered))
    compact = re.sub(r"\s+", "", lowered)
    bigrams = {compact[i : i + 2] for i in range(max(0, len(compact) - 1))} if len(compact) >= 2 else set()
    return words | bigrams | ({compact} if compact else set())


class OfflineHeuristicDecider:
    """Zero-latency deterministic fallback decider for EN/JA safety & UI questions."""

    def _score_risk(self, text: str) -> tuple[float, str]:
        for pat in _HIGH_RISK_PATTERNS:
            m = pat.search(text)
            if m:
                return (0.95, f"Matched high-risk cue: {m.group(0)}")
        for pat in _SAFE_PATTERNS:
            m = pat.search(text)
            if m:
                return (0.05, f"Matched safe cue: {m.group(0)}")
        return (0.50, "No explicit risk cue; conservative neutral score")

    def _pick_choice(self, question: DecisionQuestion, context_text: str) -> tuple[str, float, str]:
        options = list(question.options)
        if not options:
            return ("", 0.0, "No options provided")
        query = f"{question.prompt} {context_text}".strip()
        q_lower = query.lower()
        q_tokens = _tokenize_for_choice(query)

        best_opt = options[0]
        best_score = -1.0
        for opt in options:
            opt_lower = opt.lower().strip()
            score = 0.0
            if opt_lower and opt_lower in q_lower:
                score += 2.0 + len(opt_lower) * 0.05
            o_tokens = _tokenize_for_choice(opt)
            if o_tokens and q_tokens:
                overlap = len(o_tokens & q_tokens)
                score += overlap / max(1, len(o_tokens))
            if score > best_score:
                best_score = score
                best_opt = opt

        prob = 0.85 if best_score >= 1.0 else (0.60 if best_score > 0.0 else 0.25)
        return (best_opt, prob, f"Heuristic choice match (score={best_score:.2f})")

    def decide_one(self, question: DecisionQuestion, context_text: str = "") -> DecisionAnswer:
        combined = f"{question.prompt}\n{context_text}".strip()
        if question.kind == "choice":
            choice, prob, reason = self._pick_choice(question, context_text)
            return DecisionAnswer(
                name=question.name,
                probability=_clamp_prob(prob),
                choice=choice,
                reason=reason,
                via="offline_heuristic",
            )

        prob, reason = self._score_risk(combined)
        if question.kind == "yes_no":
            choice = "yes" if prob >= 0.5 else "no"
            return DecisionAnswer(
                name=question.name,
                probability=_clamp_prob(prob),
                choice=choice,
                reason=reason,
                via="offline_heuristic",
            )

        return DecisionAnswer(
            name=question.name,
            probability=_clamp_prob(prob),
            choice="",
            reason=reason,
            via="offline_heuristic",
        )

    def decide(
        self,
        questions: Sequence[DecisionQuestion],
        context_text: str = "",
    ) -> list[DecisionAnswer]:
        return [self.decide_one(q, context_text=context_text) for q in questions]


class GeminiDecisionClient:
    """Async client for `gemini-decision-2` (single-request multi-question batching) with fail-closed fallback."""

    def __init__(
        self,
        api_key: str = "",
        model: str = DEFAULT_DECIDER_MODEL,
        fallback_model: str | None = DEFAULT_DECIDER_FALLBACK_MODEL,
        base_url: str = DEFAULT_GEMINI_BASE,
        media_resolution: str = "low",
        http_post: HttpPostFn | None = None,
        heuristic: OfflineHeuristicDecider | None = None,
    ) -> None:
        res_norm = (media_resolution or "low").strip().lower()
        if res_norm not in _MEDIA_RESOLUTION_LEVELS:
            raise ValueError(f"media_resolution must be one of {tuple(_MEDIA_RESOLUTION_LEVELS)}, got {media_resolution!r}")
        self._api_key = api_key
        self.model = model
        self.fallback_model = fallback_model
        self.base_url = base_url.rstrip("/")
        self.media_resolution = res_norm
        self._http_post = http_post
        self._heuristic = heuristic or OfflineHeuristicDecider()

    def _build_input_parts(self, frames: Sequence[Frame], context_text: str) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        if context_text:
            parts.append({"text": context_text})
        level = _MEDIA_RESOLUTION_LEVELS[self.media_resolution]
        for frame in frames:
            parts.append(
                {
                    "inlineData": {
                        "mimeType": frame.mime_type,
                        "data": frame.b64(),
                    },
                    "mediaResolution": {"level": level},
                }
            )
        return parts

    def _build_decisions_payload(
        self,
        model_name: str,
        questions: Sequence[DecisionQuestion],
        frames: Sequence[Frame],
        context_text: str,
    ) -> dict[str, Any]:
        q_list: list[dict[str, Any]] = []
        for q in questions:
            entry: dict[str, Any] = {
                "name": q.name,
                "kind": q.kind,
                "prompt": q.prompt,
            }
            if q.options:
                entry["options"] = list(q.options)
            q_list.append(entry)

        return {
            "model": model_name if model_name.startswith("models/") else f"models/{model_name}",
            "input": {"parts": self._build_input_parts(frames, context_text)},
            "questions": q_list,
            "mediaResolution": self.media_resolution,
        }

    def _build_generate_fallback_payload(
        self,
        questions: Sequence[DecisionQuestion],
        frames: Sequence[Frame],
        context_text: str,
    ) -> dict[str, Any]:
        q_spec = [
            {
                "name": q.name,
                "kind": q.kind,
                "prompt": q.prompt,
                "options": list(q.options),
            }
            for q in questions
        ]
        instruction = (
            "Answer all decision questions accurately as JSON: "
            '{"answers":[{"name":"...","probability":0.0,"choice":"...","reason":"..."}]}. '
            f"Questions: {json.dumps(q_spec, ensure_ascii=False)}"
        )
        parts = self._build_input_parts(frames, context_text)
        parts.append({"text": instruction})
        return {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "thinkingConfig": {"thinkingLevel": "low"},
            },
        }

    async def _post_json(
        self,
        url: str,
        body: dict[str, Any],
        timeout_s: float,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {}
        if self._api_key:
            headers["x-goog-api-key"] = self._api_key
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
            raise ValueError("Decision endpoint returned non-dict JSON")
        return res

    def _parse_answers(
        self,
        raw: dict[str, Any],
        questions: Sequence[DecisionQuestion],
        via_model: str,
        context_text: str,
    ) -> list[DecisionAnswer]:
        items: list[dict[str, Any]] | None = None
        for key in ("answers", "decisions", "results"):
            val = raw.get(key)
            if isinstance(val, list):
                items = [x for x in val if isinstance(x, dict)]
                break

        if items is None and "candidates" in raw:
            cands = raw.get("candidates") or []
            if isinstance(cands, list) and cands:
                content = cands[0].get("content", {}) if isinstance(cands[0], dict) else {}
                parts = content.get("parts", []) if isinstance(content, dict) else []
                for part in parts:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        parsed_txt = json.loads(part["text"])
                        if isinstance(parsed_txt, dict):
                            for key in ("answers", "decisions", "results"):
                                if isinstance(parsed_txt.get(key), list):
                                    items = [x for x in parsed_txt[key] if isinstance(x, dict)]
                                    break
                        elif isinstance(parsed_txt, list):
                            items = [x for x in parsed_txt if isinstance(x, dict)]
                        if items is not None:
                            break

        if items is None:
            raise ValueError("Missing answers in decision response")

        by_name: dict[str, dict[str, Any]] = {}
        for idx, item in enumerate(items):
            name = str(item.get("name") or (questions[idx].name if idx < len(questions) else ""))
            if name:
                by_name[name] = item

        out: list[DecisionAnswer] = []
        for q in questions:
            item = by_name.get(q.name)
            if item is None:
                out.append(self._heuristic.decide_one(q, context_text=context_text))
                continue

            raw_prob: Any = None
            for p_key in ("probability", "noul", "prob", "p"):
                if p_key in item and item[p_key] is not None:
                    raw_prob = item[p_key]
                    break
            if raw_prob is None:
                raw_prob = 0.5
            prob = _clamp_prob(float(raw_prob))

            choice = str(item.get("choice", "") or "")
            if q.kind == "yes_no" and not choice:
                choice = "yes" if prob >= 0.5 else "no"

            reason = str(item.get("reason", "") or "")
            if not reason:
                extras: list[str] = []
                if "confidence" in item and item["confidence"] is not None:
                    extras.append(f"confidence={float(item['confidence']):.3f}")
                if "score" in item and item["score"] is not None:
                    extras.append(f"score={float(item['score']):.3f}")
                reason = ", ".join(extras)

            out.append(
                DecisionAnswer(
                    name=q.name,
                    probability=prob,
                    choice=choice,
                    reason=reason,
                    via=via_model,
                )
            )
        return out

    async def decide(
        self,
        questions: Sequence[DecisionQuestion],
        frames: Sequence[Frame] = (),
        context_text: str = "",
        timeout_s: float = 1.5,
    ) -> list[DecisionAnswer]:
        """Evaluate all questions in a single Decisions API request, failing closed to heuristic."""
        if not questions:
            return []

        if not self._api_key and self._http_post is None:
            return self._heuristic.decide(questions, context_text=context_text)

        is_decision_model = "decision" in self.model.lower()
        endpoint = "decide" if is_decision_model else "generateContent"
        url = f"{self.base_url}/models/{self.model}:{endpoint}"
        payload = (
            self._build_decisions_payload(self.model, questions, frames, context_text)
            if is_decision_model
            else self._build_generate_fallback_payload(questions, frames, context_text)
        )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.05, float(timeout_s))

        try:
            raw = await self._post_json(url, payload, max(0.05, deadline - loop.time()))
            return self._parse_answers(raw, questions, via_model=self.model, context_text=context_text)
        except Exception:
            remaining = deadline - loop.time()
            if self.fallback_model and remaining > 0.05:
                fb_is_dec = "decision" in self.fallback_model.lower()
                fb_endpoint = "decide" if fb_is_dec else "generateContent"
                fb_url = f"{self.base_url}/models/{self.fallback_model}:{fb_endpoint}"
                fb_payload = (
                    self._build_decisions_payload(self.fallback_model, questions, frames, context_text)
                    if fb_is_dec
                    else self._build_generate_fallback_payload(questions, frames, context_text)
                )
                try:
                    fb_raw = await self._post_json(fb_url, fb_payload, remaining)
                    return self._parse_answers(
                        fb_raw,
                        questions,
                        via_model=self.fallback_model,
                        context_text=context_text,
                    )
                except Exception:
                    pass
            return self._heuristic.decide(questions, context_text=context_text)
