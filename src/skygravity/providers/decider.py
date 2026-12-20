"""Decision client (`gemini-decision-2` / `gemini-decision-1` + `OfflineHeuristicDecider`)."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Sequence

from ..core.contracts import DecisionAnswer, DecisionQuestion, Frame, IntuitionAssessment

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


def _classify_provider_error(exc: BaseException) -> tuple[str, int | None, str]:
    """Classify provider transport/API error into (reason_code, http_status, safe_detail)."""
    if isinstance(exc, urllib.error.HTTPError):
        code = int(getattr(exc, "code", 0) or 0)
        body = getattr(exc, "_sky_error_body", "")
        if not body:
            try:
                body = exc.read().decode("utf-8", errors="replace")[:240]
            except Exception:
                body = ""
        msg = body.strip() or str(getattr(exc, "reason", "") or exc)
        return (f"http_{code}", code or None, msg[:240])
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return ("timeout", None, str(exc) or "request timed out")
    if isinstance(exc, urllib.error.URLError):
        return ("network_error", None, str(getattr(exc, "reason", exc))[:240])
    if isinstance(exc, (json.JSONDecodeError, ValueError)):
        return ("parse_error", None, str(exc)[:240])
    return (type(exc).__name__, None, str(exc)[:240])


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


def _clamp_prob(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _tokenize_for_choice(text: str) -> set[str]:
    lowered = text.lower().strip()
    words = set(re.findall(r"[a-z0-9_]+", lowered))
    compact = re.sub(r"\s+", "", lowered)
    bigrams = {compact[i : i + 2] for i in range(max(0, len(compact) - 1))} if len(compact) >= 2 else set()
    return words | bigrams | ({compact} if compact else set())


def _normalize_choice_value(choice: str, options: Sequence[str]) -> str:
    """Snap a model-returned choice label to the canonical entry in `options` when possible."""
    raw = str(choice or "").strip()
    if not raw or not options:
        return raw
    if raw in options:
        return raw
    low = raw.lower()
    for opt in options:
        if opt.strip().lower() == low:
            return opt
    return raw


_TRIAGE_MULTI_COUNT_RE = re.compile(
    r"(?<!\d)(\d{1,2})\s*(?:つ|個|件|社|サイト|ページ|タブ|種類|店舗|ホテル|候補|urls?|sites?|tabs?|pages?|stores?|vendors?|competitors?|items?|sources?)",
    re.IGNORECASE,
)
_TRIAGE_MULTI_CUE_RE = re.compile(
    r"(\b(compare|comparison|across|multiple\s+sites?|each\s+site|in\s+parallel|concurrently|all\s+tabs|fan[- ]?out|batch)\b|"
    r"(複数サイト|複数タブ|複数ページ|同時|並列|一括|比較|巡回|横断|それぞれのサイト|各サイト|食べ比べ|相見積))",
    re.IGNORECASE,
)
_TRIAGE_INTERACTIVE_PER_TAB_RE = re.compile(
    r"(\b(search|filter|paginate|pagination|form|fill|drill\s*down|investigate|explore|navigate|click\s+through|collect\s+details|quote|booking\s+check)\b|"
    r"(検索|絞り込|フィルター|フォーム|入力|遷移|ページ送り|深掘り|調査|詳細を確認|探索|見積|条件を指定|ログインして))",
    re.IGNORECASE,
)
_TRIAGE_VISUAL_CHECK_RE = re.compile(
    r"(\b(google\s*maps?|map\s+zoom|zoom|webgl|canvas|pdf\s+layout|layout|screenshot|visual|alignment|css|design|drag|resize|crop|render)\b|"
    r"(google\s*マップ|マップ|地図|縮尺|レイアウト|pdf|見た目|デザイン|ドラッグ|キャンバス|スクショ|スクリーンショット|描画|表示崩れ))",
    re.IGNORECASE,
)
_TRIAGE_SEQUENTIAL_RE = re.compile(
    r"(\b(sequentially|one\s+by\s+one|depends\s+on|wizard|checkout\s+flow|shopping\s+cart|step\s+by\s+step)\b|"
    r"(順番に|前の結果|引き継|ウィザード|ステップごと|カート|順に操作))",
    re.IGNORECASE,
)
_TRIAGE_SIDE_EFFECT_RE = re.compile(
    r"(\b(purchase|buy|checkout|pay|payment|order|book|booking|reserve|publish|post|tweet|delete|remove|submit|send|transfer|wire|approve|confirm)\b|"
    r"(購入|決済|支払|注文|予約|申込|投稿|公開|削除|送信|確定|承認|振込|送金|解約|退会))",
    re.IGNORECASE,
)
_TRIAGE_READONLY_ONLY_RE = re.compile(
    r"(\b(read[- ]?only|do\s+not\s+submit|don't\s+buy|without\s+purchasing|just\s+check|only\s+compare)\b|"
    r"(閲覧のみ|確認のみ|見るだけ|比較するだけ|購入しない|送信しない|下書きまで))",
    re.IGNORECASE,
)

_V03_EXTERNAL_TOOLS_RE = re.compile(
    r"((?<![a-zA-Z0-9_])(git|github|pull\s+request|pr|commit|branch|repo|repository|terminal|shell|bash|pytest|codebase|"
    r"refactor|edit\s+file|source\s+code|mcp|google\s+drive|gdrive|gdocs|gsheets|gmail|calendar|antigravity)(?![a-zA-Z0-9_])|"
    r"(コード編集|ソースコード|コードレビュー|リポジトリ|コミット|ブランチ|プルリク|ターミナル|シェル|ファイル編集|"
    r"ローカルファイル|テスト実行|デプロイ|google\s*ドライブ|カレンダー|メール送信|外部エージェント|外部ツール))",
    re.IGNORECASE,
)
_V03_REFLEX_SHORT_RE = re.compile(
    r"(\b(click|tap|press|scroll|focus|hover|highlight|circle|box|arrow|stop|close\s+tab|go\s+back|read\s+this)\b|"
    r"(クリック|押して|スクロール|フォーカス|ハイライト|丸をつけ|囲んで|止めて|戻って|タブを閉じて|そこを読んで))",
    re.IGNORECASE,
)
_V03_MULTI_STEP_WORK_RE = re.compile(
    r"(\b(workflow|multi[- ]?step|fill\s+out|form|register|login|draft|summarize|extract|collect|audit|"
    r"verify|prepare|report|research|investigate|check\s+all|update\s+all)\b|"
    r"(入力して|下書き|保存して|登録|手順|一連|まとめ|抽出|収集|確認して|調査|準備|レポート|更新して|転記))",
    re.IGNORECASE,
)
_V03_INTERRUPT_ABORT_RE = re.compile(
    r"(\b(stop|abort|cancel\s+all|halt|never\s+mind|forget\s+it|quit)\b|"
    r"(止めて|ストップ|中止|全部やめて|取り消|やっぱりやめ|キャンセルして))",
    re.IGNORECASE,
)
_V03_INTERRUPT_STATUS_RE = re.compile(
    r"(\b(status|progress|where\s+are\s+we|how\s+is\s+it\s+going|are\s+you\s+done|what\s+step)\b|"
    r"(今どこ|進捗|どうなった|状況|終わった|まだ|どこまで))",
    re.IGNORECASE,
)
_V03_INTERRUPT_PARALLEL_RE = re.compile(
    r"(\b(keep\s+that\s+running|in\s+parallel|meanwhile|at\s+the\s+same\s+time|also\s+open|in\s+another\s+tab)\b|"
    r"(それはそのまま|裏で続け|並行して|同時にもう|別タブで|そのまま進めて))",
    re.IGNORECASE,
)
_V03_INTERRUPT_STEER_RE = re.compile(
    r"(\b(instead|actually|only|skip|sort\s+by|filter|change\s+to|narrow\s+down|focus\s+on|"
    r"also\s+include|add|make\s+it|switch\s+to|use\s+bullet|keep\s+the\s+english|prioritize)\b|"
    r"(やっぱ|やっぱり|変更|変えて|にして|だけにして|の方[,、\s]|スキップ|飛ばして|安い順|高い順|"
    r"絞り込|条件を|代わりに|追加で|そっちじゃなくて|併記|含めて|優先して|箇条書き|ですます|敬語|常体|短めに|詳しめに))",
    re.IGNORECASE,
)
_V03_CONFIRM_APPROVE_RE = re.compile(
    r"(\b(yes|yeah|yep|ok|okay|approve|approved|confirm|confirmed|go\s+ahead|proceed|do\s+it|sure)\b|"
    r"(はい|いいよ|オーケー|オッケー|承認|許可|お願い|進めて|実行して|保存して|公開して|大丈夫))",
    re.IGNORECASE,
)
_V03_CONFIRM_DENY_RE = re.compile(
    r"(\b(no|nope|deny|denied|reject|don't|do\s+not|cancel|stop|wait)\b|"
    r"(いいえ|だめ|ダメ|やめて|拒否|キャンセル|しないで|待って|却下|いや))",
    re.IGNORECASE,
)
_V03_SIMPLIFY_CUE_RE = re.compile(
    r"(\b(only\s+one|just\s+the\s+first|single\s+item|skip\s+the\s+rest|just\s+click|almost\s+done|one\s+step\s+left)\b|"
    r"(1つだけ|一つだけ|最初だけ|それだけ|残りはスキップ|あと1手|1件だけ|単純|シンプル|クリックだけ))",
    re.IGNORECASE,
)


def assess_plan_intuition(
    goal: str,
    *,
    urls: Sequence[str] = (),
    subtasks: Sequence[str] = (),
    open_tab_count: int = 0,
    context: str = "",
    solo_threshold_s: float = 120.0,
    seconds_per_turn: float = 10.0,
    elapsed_s: float = 0.0,
    steps_taken: int = 0,
    discovered_items: int = 0,
) -> IntuitionAssessment:
    """Zero-latency System-1 gate: act immediately on small tasks, pause to plan when solo work looks >= 2 min."""
    clean_goal = str(goal or "").strip()
    threshold = max(10.0, float(solo_threshold_s))
    sec_per_turn = max(1.0, float(seconds_per_turn))

    ctx_lines = [f"Goal: {clean_goal}"]
    if urls:
        ctx_lines.append(f"URLs({len(urls)}): []")
    if subtasks:
        ctx_lines.append(f"Subtasks({len(subtasks)}): []")
    if open_tab_count > 0:
        ctx_lines.append(f"OpenTabs({int(open_tab_count)}): []")
    if context:
        ctx_lines.append(f"ExtraContext: {str(context).strip()}")
    sig = OfflineHeuristicDecider._extract_triage_signals("\n".join(ctx_lines))

    targets = max(1, int(sig["inferred_targets"] or 1))
    disc = max(0, int(discovered_items))
    effective_targets = max(targets, disc) if disc >= 2 else targets

    triggers: list[str] = []
    escalated_mid_task = False

    if effective_targets >= 2:
        turns_per_target = 5 if sig["interactive"] else 3
        est_turns = 2 + turns_per_target * effective_targets
    elif sig["visual"]:
        est_turns = 7
    elif sig["interactive"]:
        est_turns = 5
    else:
        est_turns = 3

    if sig["side_effect"]:
        est_turns += 1

    eff_elapsed = max(0.0, float(elapsed_s))
    eff_steps = max(0, int(steps_taken))

    # Mid-task escalation: task started small, then revealed fan-out or stalled past ~40% of threshold
    if disc >= 4:
        escalated_mid_task = True
        triggers.append(f"mid_task_discovered_items:{disc}")
        est_turns = max(est_turns, eff_steps + 3 * disc)

    mid_time_gate = max(45.0, threshold * 0.40)
    if eff_elapsed >= mid_time_gate and eff_steps >= 4:
        escalated_mid_task = True
        triggers.append(f"mid_task_slow_progress:{int(eff_elapsed)}s/{eff_steps}steps")
        # Project remaining work assuming at least another cycle of observed pace
        pace = eff_elapsed / max(1, eff_steps)
        est_solo_s = max(eff_elapsed + max(pace * 4.0, threshold * 0.65), est_turns * sec_per_turn)
    else:
        est_solo_s = eff_elapsed + (est_turns * sec_per_turn)

    if effective_targets >= 2:
        triggers.append(f"multi_targets:{effective_targets}")
    if sig["interactive"] and effective_targets >= 2:
        triggers.append("interactive_depth")
    if sig["side_effect"] and effective_targets >= 2:
        triggers.append("multi_target_side_effects")

    should_plan = bool(
        escalated_mid_task
        or est_solo_s >= threshold
        or (sig["side_effect"] and effective_targets >= 2)
    )
    if est_solo_s >= threshold:
        triggers.append(f"estimated_solo>={int(threshold)}s")

    if should_plan:
        if escalated_mid_task:
            rationale = (
                f"Mid-task escalation: task grew beyond quick solo work "
                f"(~{est_solo_s:.0f}s >= {threshold:.0f}s); consult decision model to plan."
            )
        else:
            rationale = (
                f"Estimated solo work ~{est_solo_s:.0f}s ({est_turns} turns) >= {threshold:.0f}s threshold; "
                "consult decision model for execution strategy and worker count."
            )
    else:
        rationale = (
            f"Small/focused task (~{est_solo_s:.0f}s, {est_turns} turns < {threshold:.0f}s threshold); "
            "act immediately without planning overhead."
        )

    return IntuitionAssessment(
        should_plan=should_plan,
        decision="needs_plan" if should_plan else "act_now",
        estimated_solo_seconds=est_solo_s,
        estimated_turns=est_turns,
        threshold_seconds=threshold,
        escalated_mid_task=escalated_mid_task,
        triggers=triggers,
        rationale=rationale,
    )


class OfflineHeuristicDecider:
    """Zero-latency deterministic fallback decider for EN/JA safety & UI questions."""

    def __init__(self) -> None:
        self.last_diagnostic: dict[str, Any] = {
            "status": "ok",
            "reason": "offline_heuristic",
            "provider": "offline",
            "model": "heuristic",
            "used_model": "offline_heuristic",
            "http_status": None,
            "detail": "",
            "latency_ms": 0.0,
        }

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

    @staticmethod
    def _extract_triage_signals(context_text: str) -> dict[str, Any]:
        goal = ""
        url_count = 0
        subtask_count = 0
        open_tab_count = 0
        discovered_count = 0
        extra = ""
        for raw_line in context_text.splitlines():
            line = raw_line.strip()
            if line.startswith("Goal:"):
                goal = line[len("Goal:") :].strip()
            elif line.startswith("URLs("):
                m = re.match(r"URLs\((\d+)\):", line)
                if m:
                    url_count = int(m.group(1))
            elif line.startswith("Subtasks("):
                m = re.match(r"Subtasks\((\d+)\):", line)
                if m:
                    subtask_count = int(m.group(1))
            elif line.startswith("OpenTabs("):
                m = re.match(r"OpenTabs\((\d+)\):", line)
                if m:
                    open_tab_count = int(m.group(1))
            elif line.startswith("DiscoveredItems("):
                m = re.match(r"DiscoveredItems\((\d+)\):", line)
                if m:
                    discovered_count = int(m.group(1))
            elif line.startswith("ExtraContext:"):
                extra = line[len("ExtraContext:") :].strip()
        text = f"{goal}\n{extra}".strip() or context_text

        explicit_nums = [int(m.group(1)) for m in _TRIAGE_MULTI_COUNT_RE.finditer(text) if int(m.group(1)) >= 2]
        inferred_targets = max([url_count, subtask_count, discovered_count, *explicit_nums], default=0)
        has_multi_cue = inferred_targets >= 2 or bool(_TRIAGE_MULTI_CUE_RE.search(text))
        if has_multi_cue and inferred_targets < 2:
            inferred_targets = max(2, open_tab_count if open_tab_count >= 2 else 2)

        interactive = bool(_TRIAGE_INTERACTIVE_PER_TAB_RE.search(text))
        visual = bool(_TRIAGE_VISUAL_CHECK_RE.search(text))
        sequential = bool(_TRIAGE_SEQUENTIAL_RE.search(text))
        side_effect = bool(_TRIAGE_SIDE_EFFECT_RE.search(text)) and not bool(_TRIAGE_READONLY_ONLY_RE.search(text))
        return {
            "goal": goal,
            "url_count": url_count,
            "subtask_count": subtask_count,
            "open_tab_count": open_tab_count,
            "inferred_targets": inferred_targets,
            "has_multi_cue": has_multi_cue,
            "interactive": interactive,
            "visual": visual,
            "sequential": sequential,
            "side_effect": side_effect,
        }

    def _decide_triage(self, question: DecisionQuestion, context_text: str) -> DecisionAnswer | None:
        if not question.name.startswith("triage_"):
            return None
        sig = self._extract_triage_signals(context_text)
        opts = list(question.options)

        if question.name == "triage_has_side_effects":
            yes = bool(sig["side_effect"])
            return DecisionAnswer(
                name=question.name,
                probability=0.90 if yes else 0.12,
                choice="yes" if yes else "no",
                reason="Matched side-effect cue in task goal" if yes else "No mutating/external side-effect cue detected",
                via="offline_heuristic",
            )

        if question.name == "triage_needs_visual_check":
            yes = bool(sig["visual"])
            return DecisionAnswer(
                name=question.name,
                probability=0.88 if yes else 0.15,
                choice="yes" if yes else "no",
                reason="Matched visual/layout inspection cue" if yes else "DOM/SceneGraph text appears sufficient",
                via="offline_heuristic",
            )

        if question.name == "triage_execution_mode":
            if sig["sequential"] or (sig["visual"] and not sig["has_multi_cue"]):
                mode, prob, reason = ("single_tab", 0.86, "Sequential or single-canvas visual task favors single_tab")
            elif sig["has_multi_cue"] and sig["interactive"] and not sig["visual"]:
                mode, prob, reason = (
                    "multi_agent",
                    0.82,
                    f"Independent multi-target interactive task (targets~{sig['inferred_targets']}) favors multi_agent",
                )
            elif sig["has_multi_cue"]:
                mode, prob, reason = (
                    "batch_tabs",
                    0.80,
                    f"Multi-target read/extract task (targets~{sig['inferred_targets']}) favors single-agent batch_tabs",
                )
            else:
                mode, prob, reason = ("single_tab", 0.72, "Single-target or unspecified scope defaults safely to single_tab")
            mode = _normalize_choice_value(mode, opts)
            return DecisionAnswer(
                name=question.name,
                probability=_clamp_prob(prob),
                choice=mode,
                reason=reason,
                via="offline_heuristic",
            )

        if question.name == "triage_recommended_agents":
            numeric_opts = [int(o) for o in opts if str(o).isdigit()]
            max_opt = max(numeric_opts) if numeric_opts else 1
            if sig["has_multi_cue"] and sig["interactive"] and not sig["sequential"] and not sig["visual"] and max_opt >= 2:
                rec = max(2, min(max_opt, int(sig["inferred_targets"] or 2)))
                choice = _normalize_choice_value(str(rec), opts)
                return DecisionAnswer(
                    name=question.name,
                    probability=0.80,
                    choice=choice,
                    reason=f"Recommended {rec} parallel worker(s) for ~{sig['inferred_targets']} independent interactive targets",
                    via="offline_heuristic",
                )
            choice = _normalize_choice_value("1", opts) if opts else "1"
            return DecisionAnswer(
                name=question.name,
                probability=0.84,
                choice=choice,
                reason="Single agent sufficient (single_tab or batch_tabs)",
                via="offline_heuristic",
            )

        return None

    @staticmethod
    def _parse_kv_context(context_text: str) -> dict[str, str]:
        kv: dict[str, str] = {}
        for raw_line in context_text.splitlines():
            line = raw_line.strip()
            if ":" in line:
                k, v = line.split(":", 1)
                key = k.strip().lower()
                if key:
                    kv[key] = v.strip()
        return kv

    def _decide_v03_route(self, question: DecisionQuestion, context_text: str) -> DecisionAnswer | None:
        if not question.name.startswith("route_"):
            return None
        sig = self._extract_triage_signals(context_text)
        opts = list(question.options)
        goal_text = f"{sig['goal']}\n{context_text}"
        needs_external = bool(_V03_EXTERNAL_TOOLS_RE.search(sig["goal"] or context_text))
        is_multi = bool(sig["has_multi_cue"] or sig["inferred_targets"] >= 2)
        is_multi_step = bool(sig["interactive"] or _V03_MULTI_STEP_WORK_RE.search(sig["goal"] or ""))
        is_reflex_short = bool(
            _V03_REFLEX_SHORT_RE.search(sig["goal"] or "")
            and not is_multi
            and not is_multi_step
            and not needs_external
            and not sig["visual"]
            and len((sig["goal"] or "").strip()) <= 64
        )

        if question.name == "route_needs_external_tools":
            return DecisionAnswer(
                name=question.name,
                probability=0.90 if needs_external else 0.10,
                choice="yes" if needs_external else "no",
                reason="Matched local code/file/terminal/external MCP cue" if needs_external else "Browser/UI runtime tools sufficient",
                via="offline_heuristic",
            )

        if question.name == "route_has_side_effects":
            yes = bool(sig["side_effect"])
            return DecisionAnswer(
                name=question.name,
                probability=0.90 if yes else 0.12,
                choice="yes" if yes else "no",
                reason="Matched side-effect cue in goal" if yes else "No irreversible side-effect cue",
                via="offline_heuristic",
            )

        if question.name == "route_needs_visual_check":
            yes = bool(sig["visual"])
            return DecisionAnswer(
                name=question.name,
                probability=0.88 if yes else 0.14,
                choice="yes" if yes else "no",
                reason="Matched visual/canvas/PDF cue" if yes else "Structured DOM/AX appears sufficient",
                via="offline_heuristic",
            )

        if question.name == "route_scale":
            if needs_external or is_multi:
                scale, prob, reason = ("long_horizon", 0.86, "Multi-target or external cross-tool workflow requires long_horizon planning")
            elif is_reflex_short:
                scale, prob, reason = ("short_reflex", 0.88, "Single immediate UI command fits short_reflex (<300ms)")
            elif is_multi_step or sig["visual"] or sig["sequential"] or sig["side_effect"]:
                scale, prob, reason = ("medium_structured", 0.82, "Single-surface multi-step task fits medium_structured")
            else:
                scale, prob, reason = ("short_reflex", 0.72, "Short focused request defaults to short_reflex")
            return DecisionAnswer(
                name=question.name,
                probability=prob,
                choice=_normalize_choice_value(scale, opts),
                reason=reason,
                via="offline_heuristic",
            )

        if question.name == "route_track":
            if needs_external:
                track, prob, reason = ("external_agent", 0.90, "External code/file/MCP tools required -> external_agent")
            elif is_multi:
                track, prob, reason = ("leader_workers", 0.85, "Multiple targets/subtasks -> leader_workers topology")
            elif is_reflex_short:
                track, prob, reason = ("reflex_live", 0.88, "Immediate single-step UI command -> reflex_live")
            elif is_multi_step or sig["visual"] or sig["sequential"] or sig["side_effect"]:
                track, prob, reason = ("solo_worker", 0.82, "Structured single-target workflow -> solo_worker")
            else:
                track, prob, reason = ("reflex_live", 0.72, "Short single-step request -> reflex_live")
            return DecisionAnswer(
                name=question.name,
                probability=prob,
                choice=_normalize_choice_value(track, opts),
                reason=reason,
                via="offline_heuristic",
            )

        if question.name == "route_recommended_workers":
            numeric_opts = [int(o) for o in opts if str(o).isdigit()]
            max_opt = max(numeric_opts) if numeric_opts else 1
            if needs_external:
                rec = 1
            elif is_multi:
                rec = max(2, min(max_opt, int(sig["inferred_targets"] or 2)))
            elif is_reflex_short:
                rec = 0 if 0 in numeric_opts else 1
            elif is_multi_step or sig["visual"] or sig["sequential"] or sig["side_effect"]:
                rec = 1
            else:
                rec = 0 if 0 in numeric_opts else 1
            return DecisionAnswer(
                name=question.name,
                probability=0.82,
                choice=_normalize_choice_value(str(rec), opts),
                reason=f"Recommended worker_count={rec} for inferred targets={sig['inferred_targets']}",
                via="offline_heuristic",
            )

        _ = goal_text
        return None

    def _decide_v03_interrupt(self, question: DecisionQuestion, context_text: str) -> DecisionAnswer | None:
        if not question.name.startswith("interrupt_"):
            return None
        kv = self._parse_kv_context(context_text)
        utterance = kv.get("utterance", context_text)
        has_pending_confirm = kv.get("pendingconfirmations", "0").strip().lower() not in {"", "0", "false", "no"}
        opts = list(question.options)

        if question.name == "interrupt_target_task":
            # Detect explicit "all" cue vs specific active task match by goal/track token overlap
            all_cue = bool(
                re.search(
                    r"(\b(all|everything|every\s+task)\b|(全部|すべて|全て|みんな|全員))",
                    utterance,
                    re.IGNORECASE,
                )
            )
            if all_cue and "all" in opts:
                return DecisionAnswer(
                    name=question.name,
                    probability=0.92,
                    choice="all",
                    reason="Utterance explicitly targets all active tasks",
                    via="offline_heuristic",
                )

            raw_tasks = kv.get("activetasks", "")
            tasks_list: list[dict[str, Any]] = []
            if raw_tasks:
                try:
                    parsed = json.loads(raw_tasks)
                    if isinstance(parsed, list):
                        tasks_list = [t for t in parsed if isinstance(t, dict)]
                except Exception:
                    tasks_list = []

            utt_tokens = _tokenize_for_choice(utterance)
            utt_low = utterance.lower()
            best_tid = ""
            best_score = -1.0
            for item in tasks_list:
                tid = str(item.get("task_id") or "")
                if not tid or (opts and tid not in opts):
                    continue
                goal_s = str(item.get("goal") or "")
                track_s = str(item.get("track") or "")
                state_s = str(item.get("state") or "")
                score = 0.0
                if tid.lower() in utt_low:
                    score += 10.0
                g_tokens = _tokenize_for_choice(goal_s)
                if g_tokens and utt_tokens:
                    overlap = utt_tokens & g_tokens
                    score += len(overlap) * 1.5
                # Domain-specific JA/EN keyword boosts for mixed doc/search/summary/translation workloads
                domain_groups = (
                    ("ドキュメント", "文書", "資料作成", "レポート", "下書き", "document", "doc", "draft", "report"),
                    ("検索", "調査", "リサーチ", "比較", "要約", "まとめ", "search", "research", "summar", "compare"),
                    ("翻訳", "英訳", "和訳", "日本語訳", "translate", "translation"),
                )
                goal_low = goal_s.lower()
                for grp in domain_groups:
                    if any(w in utt_low for w in grp) and any(w in goal_low for w in grp):
                        score += 6.0
                if has_pending_confirm and state_s == "awaiting_confirm" and (
                    _V03_CONFIRM_APPROVE_RE.search(utterance) or _V03_CONFIRM_DENY_RE.search(utterance)
                ):
                    score += 8.0
                if track_s and track_s.lower() in utt_low:
                    score += 2.0
                if score > best_score:
                    best_score = score
                    best_tid = tid

            if best_tid and best_score > 0.0:
                return DecisionAnswer(
                    name=question.name,
                    probability=0.90 if best_score >= 4.0 else 0.72,
                    choice=best_tid,
                    reason=f"Matched utterance to task {best_tid} (score={best_score:.1f})",
                    via="offline_heuristic",
                )
            fallback = opts[0] if opts else ""
            return DecisionAnswer(
                name=question.name,
                probability=0.55,
                choice=fallback,
                reason="Defaulting to primary active task",
                via="offline_heuristic",
            )

        if question.name == "interrupt_confirm_approved":
            denied = bool(_V03_CONFIRM_DENY_RE.search(utterance))
            approved = bool(_V03_CONFIRM_APPROVE_RE.search(utterance)) and not denied
            return DecisionAnswer(
                name=question.name,
                probability=0.90 if approved else (0.10 if denied else 0.50),
                choice="yes" if approved else "no",
                reason="Explicit confirmation approval" if approved else ("Explicit denial" if denied else "Ambiguous confirmation"),
                via="offline_heuristic",
            )

        if question.name == "interrupt_intent":
            if has_pending_confirm and (
                _V03_CONFIRM_APPROVE_RE.search(utterance) or _V03_CONFIRM_DENY_RE.search(utterance)
            ) and not _V03_INTERRUPT_STEER_RE.search(utterance) and not _V03_INTERRUPT_PARALLEL_RE.search(utterance):
                intent, prob, reason = ("confirm_reply", 0.92, "Pending confirmation matched approval/denial reply")
            elif _V03_INTERRUPT_ABORT_RE.search(utterance):
                intent, prob, reason = ("abort", 0.92, "Matched explicit abort/stop utterance")
            elif _V03_INTERRUPT_STATUS_RE.search(utterance):
                intent, prob, reason = ("status_query", 0.88, "Matched status/progress inquiry")
            elif _V03_INTERRUPT_PARALLEL_RE.search(utterance):
                intent, prob, reason = ("parallel_new", 0.86, "Matched parallel background task request")
            elif _V03_INTERRUPT_STEER_RE.search(utterance) or _V03_SIMPLIFY_CUE_RE.search(utterance):
                intent, prob, reason = ("steer", 0.86, "Matched mid-task steering/refinement cue")
            else:
                intent, prob, reason = ("chatter", 0.68, "No control/steering cue; treating as chatter")
            return DecisionAnswer(
                name=question.name,
                probability=prob,
                choice=_normalize_choice_value(intent, opts),
                reason=reason,
                via="offline_heuristic",
            )
        return None

    def _decide_v03_review(self, question: DecisionQuestion, context_text: str) -> DecisionAnswer | None:
        if not question.name.startswith("review_"):
            return None
        kv = self._parse_kv_context(context_text)
        opts = list(question.options)

        current_track = kv.get("currenttrack", "solo_worker").strip().lower()
        signal_kind = kv.get("signalkind", "heartbeat").strip().lower()
        signal_summary = kv.get("signalsummary", "")
        suggested = kv.get("suggesteddirection", "").strip().lower()
        try:
            error_streak = int(kv.get("errorstreak", "0") or 0)
        except ValueError:
            error_streak = 0
        try:
            discovered = int(kv.get("discovereditems", "0") or 0)
        except ValueError:
            discovered = 0
        try:
            remaining = int(kv.get("remainingsubtasks", "1") or 1)
        except ValueError:
            remaining = 1
        needs_visual = kv.get("needsvisual", "false").strip().lower() in {"true", "1", "yes"} or bool(
            _V03_EXTERNAL_TOOLS_RE.search("")
        )
        if signal_kind == "visual_required" or _TRIAGE_VISUAL_CHECK_RE.search(signal_summary):
            needs_visual = True
        needs_external = kv.get("needsexternaltools", "false").strip().lower() in {"true", "1", "yes"} or (
            signal_kind == "external_tools_required" or bool(_V03_EXTERNAL_TOOLS_RE.search(signal_summary))
        )
        simplify_cue = (
            signal_kind == "simplification_discovered"
            or suggested == "demote"
            or bool(_V03_SIMPLIFY_CUE_RE.search(signal_summary))
        )
        expand_cue = (
            signal_kind == "complexity_discovered"
            or suggested == "promote"
            or discovered >= 4
            or bool(_TRIAGE_MULTI_CUE_RE.search(signal_summary))
        )

        # Compute canonical target decision
        action = "continue"
        target_track = current_track if current_track in {"reflex_live", "solo_worker", "leader_workers", "external_agent"} else "solo_worker"
        target_workers = 1 if target_track == "solo_worker" else (max(2, min(5, discovered or 2)) if target_track == "leader_workers" else (0 if target_track == "reflex_live" else 1))
        prob = 0.84
        reason = "Current topology remains appropriate"

        if signal_kind == "human_abort":
            action, prob, reason = ("abort", 0.98, "Human requested abort")
        elif needs_external or suggested == "handoff_external":
            action, target_track, target_workers, prob, reason = (
                "handoff_external",
                "external_agent",
                1,
                0.92,
                "External code/file/MCP tools required -> handoff to external_agent",
            )
        elif signal_kind == "safety_gate" or suggested == "ask_user":
            action, prob, reason = ("ask_user", 0.92, "Confirmation or user clarification needed")
        elif simplify_cue and current_track != "reflex_live":
            action = "demote"
            if current_track == "external_agent":
                target_track, target_workers = ("solo_worker", 1)
            elif current_track == "leader_workers":
                target_track, target_workers = ("solo_worker", 1)
            else:
                target_track, target_workers = ("reflex_live", 0)
            prob, reason = (0.86, f"Task simplified -> demote from {current_track} to {target_track}")
        elif expand_cue and current_track in {"reflex_live", "solo_worker"}:
            action = "promote"
            if current_track == "reflex_live" and discovered < 2 and not _TRIAGE_MULTI_CUE_RE.search(signal_summary):
                target_track, target_workers = ("solo_worker", 1)
            else:
                target_track = "leader_workers"
                target_workers = max(2, min(5, discovered if discovered >= 2 else 3))
            prob, reason = (0.86, f"Discovered complexity/fan-out -> promote to {target_track}")
        elif signal_kind == "stalled_or_failed" or error_streak >= 2:
            if current_track == "reflex_live":
                action, target_track, target_workers, prob, reason = (
                    "promote",
                    "solo_worker",
                    1,
                    0.88,
                    "Consecutive errors on reflex_live -> promote to solo_worker",
                )
            elif current_track == "solo_worker":
                action, target_track, target_workers, prob, reason = (
                    "promote",
                    "leader_workers",
                    2,
                    0.88,
                    "Stalled/errored on solo_worker -> promote to leader_workers (Neon Leader)",
                )
            elif current_track == "leader_workers":
                action, target_track, prob, reason = (
                    "replan_with_leader",
                    "leader_workers",
                    0.86,
                    "Errors on leader_workers -> trigger Leader replan",
                )
            else:
                action, prob, reason = ("ask_user", 0.85, "External track stalled -> ask user")
        elif signal_kind == "visual_required":
            if current_track == "reflex_live":
                action, target_track, target_workers, prob, reason = (
                    "promote",
                    "solo_worker",
                    1,
                    0.86,
                    "Visual/canvas verification required -> promote to solo_worker with visual enabled",
                )
            else:
                action, prob, reason = ("reconfigure_workers", 0.85, "Enable visual grounding on active workers")
        elif signal_kind == "human_steer":
            if suggested == "replan" or current_track in {"leader_workers", "solo_worker"}:
                action, prob, reason = ("replan_with_leader", 0.85, "Human steering requires Leader plan revision")
            else:
                action, prob, reason = ("continue", 0.78, "Apply minor human steer in place")
        elif signal_kind == "phase_complete":
            if current_track == "leader_workers" and remaining <= 1:
                action, target_track, target_workers, prob, reason = (
                    "demote",
                    "solo_worker",
                    1,
                    0.82,
                    "Parallel phase completed with <=1 remaining subtask -> demote to solo_worker",
                )
            else:
                action, prob, reason = ("continue", 0.84, "Proceed to next planned phase")

        if question.name == "review_action":
            return DecisionAnswer(
                name=question.name,
                probability=prob,
                choice=_normalize_choice_value(action, opts),
                reason=reason,
                via="offline_heuristic",
            )
        if question.name == "review_target_track":
            return DecisionAnswer(
                name=question.name,
                probability=prob,
                choice=_normalize_choice_value(target_track, opts),
                reason=reason,
                via="offline_heuristic",
            )
        if question.name == "review_target_workers":
            numeric_opts = [int(o) for o in opts if str(o).isdigit()]
            max_opt = max(numeric_opts) if numeric_opts else max(1, target_workers)
            clamped = max(0 if 0 in numeric_opts else 1, min(max_opt, target_workers))
            return DecisionAnswer(
                name=question.name,
                probability=prob,
                choice=_normalize_choice_value(str(clamped), opts),
                reason=f"Target workers={clamped}",
                via="offline_heuristic",
            )
        if question.name == "review_needs_visual":
            return DecisionAnswer(
                name=question.name,
                probability=0.88 if needs_visual else 0.14,
                choice="yes" if needs_visual else "no",
                reason="Visual check needed" if needs_visual else "DOM/AX sufficient",
                via="offline_heuristic",
            )
        return None

    def _pick_choice(self, question: DecisionQuestion, context_text: str) -> tuple[str, float, str]:
        options = list(question.options)
        if not options:
            return ("", 0.0, "No options provided")
        ctx_lower = context_text.lower().strip()
        ctx_tokens = _tokenize_for_choice(context_text)
        query = f"{question.prompt} {context_text}".strip()
        q_lower = query.lower()
        q_tokens = _tokenize_for_choice(query)

        best_opt = options[0]
        best_score = -1.0
        for opt in options:
            opt_lower = opt.lower().strip()
            score = 0.0
            if opt_lower and opt_lower in ctx_lower:
                score += 3.0 + len(opt_lower) * 0.05
            elif opt_lower and opt_lower in q_lower:
                score += 2.0 + len(opt_lower) * 0.05
            o_tokens = _tokenize_for_choice(opt)
            if o_tokens and ctx_tokens:
                score += 1.5 * (len(o_tokens & ctx_tokens) / max(1, len(o_tokens)))
            if o_tokens and q_tokens:
                overlap = len(o_tokens & q_tokens)
                score += overlap / max(1, len(o_tokens))
            if score > best_score:
                best_score = score
                best_opt = opt

        prob = 0.85 if best_score >= 1.0 else (0.60 if best_score > 0.0 else 0.25)
        return (best_opt, prob, f"Heuristic choice match (score={best_score:.2f})")

    def decide_one(self, question: DecisionQuestion, context_text: str = "") -> DecisionAnswer:
        triage_ans = self._decide_triage(question, context_text)
        if triage_ans is not None:
            return triage_ans
        for handler in (self._decide_v03_route, self._decide_v03_interrupt, self._decide_v03_review):
            v03_ans = handler(question, context_text)
            if v03_ans is not None:
                return v03_ans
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
        *,
        frames: Sequence[Frame] = (),
        timeout_s: float | None = None,
    ) -> list[DecisionAnswer]:
        _ = (frames, timeout_s)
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
        api_key_provider: Callable[[], str | None] | None = None,
    ) -> None:
        res_norm = (media_resolution or "low").strip().lower()
        if res_norm not in _MEDIA_RESOLUTION_LEVELS:
            raise ValueError(f"media_resolution must be one of {tuple(_MEDIA_RESOLUTION_LEVELS)}, got {media_resolution!r}")
        self._api_key = api_key
        self._api_key_provider = api_key_provider
        self.model = model
        self.fallback_model = fallback_model
        self.base_url = base_url.rstrip("/")
        self.media_resolution = res_norm
        self._http_post = http_post
        self._heuristic = heuristic or OfflineHeuristicDecider()
        self.last_diagnostic: dict[str, Any] = {
            "status": "idle",
            "reason": "",
            "model": self.model,
            "used_model": "",
            "fallback_model": self.fallback_model or "",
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
        input_items: list[dict[str, Any]] = []
        if context_text:
            input_items.append({"type": "text", "text": context_text})
        for frame in frames:
            input_items.append(
                {
                    "type": "image",
                    "data": frame.b64(),
                    "mime_type": frame.mime_type,
                    "resolution": self.media_resolution,
                }
            )
        if not input_items:
            input_items.append({"type": "text", "text": "Evaluate the requested decision questions."})

        q_map: dict[str, dict[str, Any]] = {}
        for q in questions:
            if q.kind == "choice" and len(q.options) >= 2:
                q_map[q.name] = {
                    "type": "choice",
                    "instructions": q.prompt,
                    "criteria": {opt: opt for opt in q.options},
                }
            else:
                q_map[q.name] = {
                    "type": "noul",
                    "instructions": q.prompt,
                }

        clean_model = model_name[len("models/") :] if model_name.startswith("models/") else model_name
        return {
            "model": clean_model,
            "input": input_items,
            "questions": q_map,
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
            raise ValueError("Decision endpoint returned non-dict JSON")
        usage = res.get("usageMetadata") or res.get("usage") or {}
        self.last_usage = {k: v for k, v in usage.items() if type(v) is int and "token" in k.lower()} if isinstance(usage, dict) else {}
        return res

    def _parse_answers(
        self,
        raw: dict[str, Any],
        questions: Sequence[DecisionQuestion],
        via_model: str,
        context_text: str,
    ) -> list[DecisionAnswer]:
        by_name: dict[str, dict[str, Any]] = {}
        items: list[dict[str, Any]] | None = None
        for key in ("answers", "decisions", "results"):
            val = raw.get(key)
            if isinstance(val, dict):
                for k, v in val.items():
                    if isinstance(v, dict):
                        by_name[str(k)] = v
                break
            if isinstance(val, list):
                items = [x for x in val if isinstance(x, dict)]
                break

        if not by_name and items is None and "candidates" in raw:
            cands = raw.get("candidates") or []
            if isinstance(cands, list) and cands:
                content = cands[0].get("content", {}) if isinstance(cands[0], dict) else {}
                parts = content.get("parts", []) if isinstance(content, dict) else []
                for part in parts:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        parsed_txt = json.loads(part["text"])
                        if isinstance(parsed_txt, dict):
                            for key in ("answers", "decisions", "results"):
                                val = parsed_txt.get(key)
                                if isinstance(val, dict):
                                    for k, v in val.items():
                                        if isinstance(v, dict):
                                            by_name[str(k)] = v
                                    break
                                if isinstance(val, list):
                                    items = [x for x in val if isinstance(x, dict)]
                                    break
                        elif isinstance(parsed_txt, list):
                            items = [x for x in parsed_txt if isinstance(x, dict)]
                        if by_name or items is not None:
                            break

        if not by_name and items is None:
            raise ValueError("Missing answers in decision response")

        if items is not None:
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

        t0 = time.perf_counter()
        api_key = self._resolve_api_key()
        if not api_key and self._http_post is None:
            self.last_diagnostic = {
                "status": "fallback_heuristic",
                "reason": "api_key_missing",
                "model": self.model,
                "used_model": "offline_heuristic",
                "fallback_model": self.fallback_model or "",
                "http_status": None,
                "detail": "GEMINI_API_KEY is not configured",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return self._heuristic.decide(questions, context_text=context_text)

        is_decision_model = "decision" in self.model.lower()
        url = (
            f"{self.base_url}/decisions"
            if is_decision_model
            else f"{self.base_url}/models/{self.model}:generateContent"
        )
        payload = (
            self._build_decisions_payload(self.model, questions, frames, context_text)
            if is_decision_model
            else self._build_generate_fallback_payload(questions, frames, context_text)
        )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.05, float(timeout_s))

        try:
            raw = await self._post_json(url, payload, max(0.05, deadline - loop.time()))
            answers = self._parse_answers(raw, questions, via_model=self.model, context_text=context_text)
            self.last_diagnostic = {
                "status": "ok",
                "reason": "ok",
                "model": self.model,
                "used_model": self.model,
                "fallback_model": self.fallback_model or "",
                "http_status": 200,
                "detail": "",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return answers
        except Exception as primary_exc:
            p_reason, p_status, p_detail = _classify_provider_error(primary_exc)
            remaining = deadline - loop.time()
            # Ensure fallback gets reasonable budget when caller allows >=1s total timeout
            fb_timeout = max(remaining, min(float(timeout_s), 3.0)) if float(timeout_s) >= 1.0 else remaining
            if self.fallback_model and fb_timeout > 0.05:
                fb_is_dec = "decision" in self.fallback_model.lower()
                fb_url = (
                    f"{self.base_url}/decisions"
                    if fb_is_dec
                    else f"{self.base_url}/models/{self.fallback_model}:generateContent"
                )
                fb_payload = (
                    self._build_decisions_payload(self.fallback_model, questions, frames, context_text)
                    if fb_is_dec
                    else self._build_generate_fallback_payload(questions, frames, context_text)
                )
                try:
                    fb_raw = await self._post_json(fb_url, fb_payload, fb_timeout)
                    answers = self._parse_answers(
                        fb_raw,
                        questions,
                        via_model=self.fallback_model,
                        context_text=context_text,
                    )
                    self.last_diagnostic = {
                        "status": "fallback_ok",
                        "reason": f"primary_{p_reason}",
                        "model": self.model,
                        "used_model": self.fallback_model,
                        "fallback_model": self.fallback_model,
                        "http_status": p_status,
                        "detail": f"primary({self.model}): {p_reason} ({p_detail}); succeeded via {self.fallback_model}",
                        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    }
                    return answers
                except Exception as fb_exc:
                    f_reason, f_status, f_detail = _classify_provider_error(fb_exc)
                    self.last_diagnostic = {
                        "status": "fallback_heuristic",
                        "reason": f_reason,
                        "model": self.model,
                        "used_model": "offline_heuristic",
                        "fallback_model": self.fallback_model,
                        "http_status": f_status if f_status is not None else p_status,
                        "detail": f"primary({self.model}): {p_reason} ({p_detail}); fallback({self.fallback_model}): {f_reason} ({f_detail})",
                        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    }
                    return self._heuristic.decide(questions, context_text=context_text)

            self.last_diagnostic = {
                "status": "fallback_heuristic",
                "reason": p_reason,
                "model": self.model,
                "used_model": "offline_heuristic",
                "fallback_model": self.fallback_model or "",
                "http_status": p_status,
                "detail": f"primary({self.model}): {p_reason} ({p_detail})",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return self._heuristic.decide(questions, context_text=context_text)
