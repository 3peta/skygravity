"""3-tier target resolution and per-PID accessibility query circuit breaker."""

from __future__ import annotations

import difflib
import hashlib
import inspect
import re
import time
from dataclasses import dataclass
from typing import Any

from skygravity.core.contracts import (
    BBoxPx,
    DecisionAnswer,
    DecisionQuestion,
    Frame,
    SceneNode,
    clean_ui_text,
)
from skygravity.perception.page_profiles import PageProfileStore, normalize_page_key
from skygravity.perception.scene_graph import SceneGraph, classify_node_risk

_ORDINAL_PATTERNS: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"(?:\b(?:first|1st)\b|1番目|一番目|最初(?:の)?)", re.IGNORECASE), 0),
    (re.compile(r"(?:\b(?:second|2nd)\b|2番目|二番目)", re.IGNORECASE), 1),
    (re.compile(r"(?:\b(?:third|3rd)\b|3番目|三番目)", re.IGNORECASE), 2),
    (re.compile(r"(?:\b(?:fourth|4th)\b|4番目|四番目)", re.IGNORECASE), 3),
    (re.compile(r"(?:\b(?:last|final)\b|最後(?:の)?)", re.IGNORECASE), -1),
]

_ROLE_HINT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?:\b(?:searchbox|search\s+field|search\s+box|search)\b|検索欄|検索ボックス|検索)", re.IGNORECASE), "searchbox"),
    (re.compile(r"(?:\b(?:textbox|text\s+field|text\s+box|input|field|textarea)\b|入力欄|テキストボックス|テキスト)", re.IGNORECASE), "textbox"),
    (re.compile(r"(?:\b(?:checkbox|check\s+box)\b|チェックボックス|チェック)", re.IGNORECASE), "checkbox"),
    (re.compile(r"(?:\b(?:combobox|combo\s+box|dropdown|select)\b|コンボボックス|ドロップダウン)", re.IGNORECASE), "combobox"),
    (re.compile(r"(?:\b(?:menuitem|menu\s+item)\b|メニュー項目|メニュー)", re.IGNORECASE), "menuitem"),
    (re.compile(r"(?:\b(?:button|btn)\b|ボタン)", re.IGNORECASE), "button"),
    (re.compile(r"(?:\b(?:link|hyperlink)\b|リンク)", re.IGNORECASE), "link"),
    (re.compile(r"(?:\btab\b|タブ)", re.IGNORECASE), "tab"),
    (re.compile(r"(?:\b(?:heading|header)\b|見出し)", re.IGNORECASE), "heading"),
]


@dataclass(slots=True)
class _PIDState:
    last_query_time: float | None = None
    consecutive_timeouts: int = 0
    tripped_until: float = 0.0
    last_elapsed_s: float = 0.0


class PIDQueryLimiter:
    """Rate limiter and consecutive-timeout circuit breaker per OS process ID."""

    def __init__(
        self,
        max_hz: float = 4.0,
        timeout_s: float = 0.15,
        trip_after_timeouts: int = 3,
        cooldown_s: float = 10.0,
    ) -> None:
        self.max_hz = float(max_hz)
        self.timeout_s = float(timeout_s)
        self.trip_after_timeouts = max(1, int(trip_after_timeouts))
        self.cooldown_s = float(cooldown_s)
        self._states: dict[int, _PIDState] = {}

    def _state(self, pid: int) -> _PIDState:
        st = self._states.get(pid)
        if st is None:
            st = _PIDState()
            self._states[pid] = st
        return st

    def allow_query(self, pid: int, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else float(now)
        st = self._state(pid)

        if st.tripped_until > 0.0:
            if ts < st.tripped_until:
                return False
            # Cooldown expired: allow a half-open probe
            st.tripped_until = 0.0

        if self.max_hz > 0.0 and st.last_query_time is not None:
            min_interval = 1.0 / self.max_hz
            if (ts - st.last_query_time) < (min_interval - 1e-9):
                return False

        st.last_query_time = ts
        return True

    def record_success(self, pid: int, elapsed_s: float, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else float(now)
        st = self._state(pid)
        st.last_query_time = ts
        st.last_elapsed_s = float(elapsed_s)
        st.consecutive_timeouts = 0
        st.tripped_until = 0.0

    def record_timeout(self, pid: int, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else float(now)
        st = self._state(pid)
        st.last_query_time = ts
        st.consecutive_timeouts += 1
        if st.consecutive_timeouts >= self.trip_after_timeouts:
            st.tripped_until = ts + self.cooldown_s


@dataclass(slots=True)
class ResolvedTarget:
    """Resolved target coordinates and metadata from SceneGraph, Decider, or Vision Grounder."""

    node: SceneNode | None
    x: int
    y: int
    label: str
    via: str
    latency_ms: float


def _parse_query_hints(query: str) -> tuple[str, int | None, str | None]:
    cleaned = clean_ui_text(query)
    ordinal: int | None = None
    role_hint: str | None = None

    working = cleaned
    for pattern, idx in _ORDINAL_PATTERNS:
        if pattern.search(working):
            ordinal = idx
            working = pattern.sub(" ", working)
            break

    for pattern, role in _ROLE_HINT_PATTERNS:
        if pattern.search(working):
            role_hint = role
            working = pattern.sub(" ", working)
            break

    core = " ".join(working.replace("の", " ").split()).strip()
    return (core.lower(), ordinal, role_hint)


_QUERY_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "of",
        "to",
        "in",
        "on",
        "at",
        "for",
        "with",
        "by",
        "from",
        "next",
        "near",
        "beside",
        "under",
        "above",
        "left",
        "right",
        "top",
        "bottom",
        "icon",
        "button",
        "btn",
        "link",
        "field",
        "input",
        "box",
        "tab",
        "menu",
        "item",
        "element",
        "隣",
        "横",
        "右",
        "左",
        "上",
        "下",
        "近く",
        "ボタン",
        "アイコン",
        "リンク",
        "欄",
    }
)
_CONTENT_TOKEN_RE = re.compile(r"[\w\u3040-\u30ff\u4e00-\u9fff]+")
_SPATIAL_PREPOSITION_RE = re.compile(
    r"(?:\b(?:next\s+to|near|beside|under|above)\b|隣|横|近く)",
    re.IGNORECASE,
)


def _score_node(
    node: SceneNode,
    full_query_lower: str,
    core_query_lower: str,
    role_hint: str | None,
) -> float:
    label_l = clean_ui_text(node.label).lower()
    value_l = clean_ui_text(node.value).lower()
    help_l = clean_ui_text(node.help_text).lower()

    if node.source == "visual" and label_l != full_query_lower:
        return 0.0

    role_matches = role_hint is not None and (
        node.role == role_hint or (role_hint == "searchbox" and node.role == "textbox")
    )

    if not core_query_lower:
        if role_hint is not None:
            if not role_matches:
                return 0.0
            score = 0.85 if node.role == role_hint else 0.72
            if node.enabled:
                score += 0.05
            return score
        core_query_lower = full_query_lower

    if role_hint is not None and not role_matches and not label_l:
        return 0.0

    q_content = [t for t in _CONTENT_TOKEN_RE.findall(core_query_lower) if t not in _QUERY_STOPWORDS]
    has_direct_core_match = any(
        cand
        and (
            cand == core_query_lower
            or cand == full_query_lower
            or (core_query_lower and core_query_lower in cand)
        )
        for cand in (label_l, help_l, value_l)
    )
    required_tokens: list[str] = []
    if q_content and not has_direct_core_match:
        required_tokens = [q_content[0]] if _SPATIAL_PREPOSITION_RE.search(full_query_lower) else q_content
        if not any(
            cand and any(tok in cand for tok in required_tokens)
            for cand in (label_l, help_l, value_l)
        ):
            return 0.0

    best_text_score = 0.0
    for candidate_text, weight in ((label_l, 1.0), (help_l, 0.85), (value_l, 0.75)):
        if not candidate_text:
            continue
        if required_tokens and not (
            candidate_text == core_query_lower
            or candidate_text == full_query_lower
            or (core_query_lower and core_query_lower in candidate_text)
            or any(tok in candidate_text for tok in required_tokens)
        ):
            continue
        if candidate_text == core_query_lower or candidate_text == full_query_lower:
            s = 1.0
        elif candidate_text.startswith(core_query_lower) and core_query_lower:
            s = 0.90
        elif core_query_lower and core_query_lower in candidate_text:
            s = 0.82
        elif len(candidate_text) >= 2 and candidate_text in full_query_lower:
            s = 0.74
        else:
            q_tokens = set(core_query_lower.split())
            t_tokens = set(candidate_text.split())
            overlap = len(q_tokens & t_tokens) / max(1, len(q_tokens)) if q_tokens else 0.0
            seq = difflib.SequenceMatcher(None, core_query_lower, candidate_text).ratio()
            s = max(overlap * 0.78, seq * 0.72)
        best_text_score = max(best_text_score, s * weight)

    if best_text_score <= 0.0:
        return 0.0

    if role_matches:
        best_text_score += 0.15 if node.role == role_hint else 0.08
    elif role_hint is not None and best_text_score > 0.0:
        best_text_score -= 0.15

    if node.enabled and best_text_score > 0.0:
        best_text_score += 0.03

    return max(0.0, best_text_score)


class TargetResolver:
    """3-tier target resolver: SceneGraph/PageCache -> Decision API choice -> Vision grounder."""

    def __init__(
        self,
        scene_graph: SceneGraph,
        decider: Any = None,
        grounder: Any = None,
        page_profiles: PageProfileStore | None = None,
    ) -> None:
        self.scene_graph = scene_graph
        self.decider = decider
        self.grounder = grounder
        self.page_profiles = page_profiles

    @staticmethod
    def _latency_ms(start_perf: float) -> float:
        return round((time.perf_counter() - start_perf) * 1000.0, 3)

    async def resolve(
        self,
        target_id: str | None = None,
        query: str | None = None,
        frame: Frame | None = None,
    ) -> ResolvedTarget | None:
        t0 = time.perf_counter()

        # Tier 1a: Exact ID lookup
        if target_id:
            node = self.scene_graph.get_node(target_id)
            if node is not None:
                cx, cy = node.bbox_px.center
                return ResolvedTarget(
                    node=node,
                    x=cx,
                    y=cy,
                    label=node.label,
                    via="scene_id",
                    latency_ms=self._latency_ms(t0),
                )
            if not query:
                return None

        clean_query = clean_ui_text(query or "")
        if not clean_query:
            return None

        page_key = normalize_page_key(
            self.scene_graph.page_url,
            self.scene_graph.app_name,
            self.scene_graph.window_title,
        )

        # Tier 1a.5: Page Profile Anchor Cache (0 ms / 0 tokens)
        if self.page_profiles is not None and page_key:
            cached_node = self.page_profiles.lookup_anchor(
                page_key,
                clean_query,
                self.scene_graph.nodes,
            )
            if cached_node is not None:
                cx, cy = cached_node.bbox_px.center
                return ResolvedTarget(
                    node=cached_node,
                    x=cx,
                    y=cy,
                    label=cached_node.label,
                    via="page_profile_cache",
                    latency_ms=self._latency_ms(t0),
                )

        # Tier 1b: Local fuzzy + role + ordinal matching
        core_q, ordinal, role_hint = _parse_query_hints(clean_query)
        full_q = clean_query.lower()

        scored: list[tuple[float, SceneNode]] = []
        for node in self.scene_graph.nodes.values():
            if node.source == "visual" and clean_ui_text(node.label).lower() != full_q:
                continue
            label_l = clean_ui_text(node.label).lower()
            value_l = clean_ui_text(node.value).lower()
            help_l = clean_ui_text(node.help_text).lower()
            if not label_l and not value_l and not help_l:
                if not (ordinal is not None and not core_q):
                    continue
            score = _score_node(node, full_q, core_q, role_hint)
            if score >= 0.55:
                scored.append((score, node))

        if scored:
            if ordinal is not None:
                # For ordinals ("first button", "2nd item"), order matching candidates by reading order (y, x)
                ordered = sorted(
                    (node for _, node in scored),
                    key=lambda n: (n.bbox_px.y, n.bbox_px.x),
                )
                picked: SceneNode | None = None
                if ordinal == -1:
                    picked = ordered[-1]
                elif 0 <= ordinal < len(ordered):
                    picked = ordered[ordinal]
                if picked is not None:
                    if self.page_profiles is not None and page_key:
                        self.page_profiles.record_anchor(page_key, clean_query, picked)
                    cx, cy = picked.bbox_px.center
                    return ResolvedTarget(
                        node=picked,
                        x=cx,
                        y=cy,
                        label=picked.label,
                        via="scene_fuzzy",
                        latency_ms=self._latency_ms(t0),
                    )
            else:
                scored.sort(key=lambda item: item[0], reverse=True)
                best_score, best_node = scored[0]
                if best_score >= 0.65:
                    if self.page_profiles is not None and page_key:
                        self.page_profiles.record_anchor(page_key, clean_query, best_node)
                    cx, cy = best_node.bbox_px.center
                    return ResolvedTarget(
                        node=best_node,
                        x=cx,
                        y=cy,
                        label=best_node.label,
                        via="scene_fuzzy",
                        latency_ms=self._latency_ms(t0),
                    )

        # Tier 2: Decider choice over numbered visible nodes with meaningful text
        if self.decider is not None and self.scene_graph.nodes:
            candidates = [
                node
                for node in self.scene_graph.nodes.values()
                if bool(clean_ui_text(node.label) or clean_ui_text(node.value) or clean_ui_text(node.help_text))
            ][:40]
            if candidates:
                none_option = "0: NONE (no visible element matches)"
                candidate_options = [
                    f"{idx}: [{node.id}] ({node.role}) {clean_ui_text(node.label) or clean_ui_text(node.value) or clean_ui_text(node.help_text)}"
                    for idx, node in enumerate(candidates, 1)
                ]
                options = [none_option, *candidate_options]
                question = DecisionQuestion(
                    name="pick",
                    kind="choice",
                    prompt=(
                        f"Select the UI element that best matches query {clean_query!r}, "
                        "or choose '0: NONE (no visible element matches)' if none clearly match."
                    ),
                    options=options,
                )
                maybe_answer = self.decider.decide([question])
                raw_answer = await maybe_answer if inspect.isawaitable(maybe_answer) else maybe_answer
                answer: DecisionAnswer | None = None
                if isinstance(raw_answer, DecisionAnswer):
                    answer = raw_answer
                elif isinstance(raw_answer, (list, tuple)) and raw_answer:
                    first = raw_answer[0]
                    if isinstance(first, DecisionAnswer):
                        answer = first

                if answer is not None and answer.choice:
                    choice_str = str(answer.choice).strip()
                    choice_upper = choice_str.upper()
                    is_none_choice = (
                        choice_str.startswith("0")
                        or "NONE" in choice_upper
                    )
                    prob = float(answer.probability)
                    low_confidence = (
                        prob < 0.55
                        or (answer.via == "offline_heuristic" and prob < 0.65)
                    )
                    if not is_none_choice and not low_confidence:
                        chosen: SceneNode | None = None
                        for node in candidates:
                            if f"[{node.id}]" in choice_str or choice_str == node.id:
                                chosen = node
                                break
                        if chosen is None:
                            for opt, node in zip(candidate_options, candidates):
                                if choice_str == opt:
                                    chosen = node
                                    break
                        if chosen is None:
                            m_num = re.match(r"^\s*(\d+)(?:\s*:.*)?$", choice_str)
                            if m_num:
                                idx = int(m_num.group(1)) - 1
                                if 0 <= idx < len(candidates):
                                    chosen = candidates[idx]
                        if chosen is not None:
                            if self.page_profiles is not None and page_key:
                                self.page_profiles.record_anchor(page_key, clean_query, chosen)
                            cx, cy = chosen.bbox_px.center
                            return ResolvedTarget(
                                node=chosen,
                                x=cx,
                                y=cy,
                                label=chosen.label,
                                via="decider_choice",
                                latency_ms=self._latency_ms(t0),
                            )

        # Tier 3: Vision grounder fallback
        if self.grounder is not None and frame is not None:
            coords = await self.grounder.locate(clean_query, frame)
            if coords is not None:
                px, py = int(coords[0]), int(coords[1])
                sw, sh = self.scene_graph.screen_size
                if sw <= 0 or sh <= 0:
                    sw, sh = max(1, frame.width), max(1, frame.height)
                vid = "v_" + hashlib.sha1(f"{clean_query}|{px}|{py}".encode("utf-8")).hexdigest()[:8]
                bbox = BBoxPx(max(0, px - 12), max(0, py - 12), 24, 24)
                vnode = SceneNode(
                    id=vid,
                    role="button",
                    label=clean_query,
                    norm_box=bbox.to_norm1000(sw, sh),
                    bbox_px=bbox,
                    risk=classify_node_risk(clean_query, "button"),
                    source="visual",
                    window_title=self.scene_graph.window_title,
                    app_name=self.scene_graph.app_name,
                )
                self.scene_graph.merge_visual_nodes(
                    [vnode],
                    dhash=frame.dhash if frame is not None else 0,
                )
                return ResolvedTarget(
                    node=vnode,
                    x=px,
                    y=py,
                    label=vnode.label,
                    via="vision_grounder",
                    latency_ms=self._latency_ms(t0),
                )

        return None
