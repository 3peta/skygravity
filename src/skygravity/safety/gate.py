"""4-layer Safety Gate with shell obfuscation normalization and EN/JA UI semantic risk floor."""

from __future__ import annotations

import asyncio
import inspect
import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any

from skygravity.core.contracts import (
    Command,
    DecisionAnswer,
    DecisionQuestion,
    Frame,
    SafetyVerdict,
    SceneNode,
    clean_ui_text,
    is_browser_address_bar,
)

# ---------------------------------------------------------------------------
# Shell obfuscation normalization & Hard Deny patterns (Layer 1)
# ---------------------------------------------------------------------------

_BACKSLASH_NEWLINE_RE = re.compile(r"\\\r?\n")
_IFS_RE = re.compile(r"\$\{?IFS\}?")
_ANSI_C_QUOTE_RE = re.compile(r"\$'((?:\\.|[^'\\])*)'")
_EMPTY_QUOTES_RE = re.compile(r"''|\"\"")
_WORD_QUOTED_SEG_RE = re.compile(r"""(['"])([A-Za-z0-9_./:=+-]+)\1""")
_BACKSLASH_ALNUM_RE = re.compile(r"\\([A-Za-z0-9])")
_HORIZONTAL_WS_RE = re.compile(r"[ \t]+")


def _decode_ansi_c_inner(match: re.Match[str]) -> str:
    inner = match.group(1)
    # Decode simple \xHH hex escapes if present, then drop remaining backslashes before chars
    inner = re.sub(
        r"\\x([0-9A-Fa-f]{2})",
        lambda m: chr(int(m.group(1), 16)),
        inner,
    )
    inner = inner.replace(r"\\", "\\").replace(r"\'", "'")
    return inner


def normalize_shell_obfuscation(text: str) -> str:
    """Normalize shell obfuscation tricks while preserving line breaks for line checks.

    - Strips Unicode format (`Cf`) characters (e.g. U+200B zero-width space)
    - Joins backslash-newlines (`\\\\\\r?\\n`)
    - Expands `$IFS` / `${IFS}` to a single space
    - Unwraps shell quote-splitting (`s"u"do` -> `sudo`, `ba''sh` -> `bash`, `$'curl'` -> `curl`)
    - Drops backslashes before ASCII alphanumerics (`r\\m -rf` -> `rm -rf`)
    """
    if not isinstance(text, str) or not text:
        return ""

    # Strip Unicode Cf format characters (zero-width joiners/spaces, bidi marks, BOM)
    cleaned = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    # Join shell line continuations
    cleaned = _BACKSLASH_NEWLINE_RE.sub("", cleaned)
    # Expand $IFS / ${IFS}
    cleaned = _IFS_RE.sub(" ", cleaned)

    # Iteratively unwrap quote-splitting and backslash-alnum obfuscations
    for _ in range(4):
        prev = cleaned
        cleaned = _ANSI_C_QUOTE_RE.sub(_decode_ansi_c_inner, cleaned)
        cleaned = _EMPTY_QUOTES_RE.sub("", cleaned)
        cleaned = _WORD_QUOTED_SEG_RE.sub(r"\2", cleaned)
        cleaned = _BACKSLASH_ALNUM_RE.sub(r"\1", cleaned)
        if cleaned == prev:
            break

    # Collapse horizontal whitespace per line while preserving line breaks
    cleaned = _HORIZONTAL_WS_RE.sub(" ", cleaned)
    return cleaned.strip()


HARD_DENY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "rm_rf",
        re.compile(
            r"\b(?:(?:/usr)?/bin/)?rm\s+"
            r"(?:-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*|-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*"
            r"|-r\s+-f|-f\s+-r|--recursive\s+--force|--force\s+--recursive)\b",
            re.IGNORECASE,
        ),
    ),
    ("privilege_escalation", re.compile(r"\b(?:sudo|doas)\b", re.IGNORECASE)),
    ("mkfs", re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b", re.IGNORECASE)),
    ("dd_if", re.compile(r"\bdd\b[^\n;|&]*\bif=", re.IGNORECASE)),
    (
        "fork_bomb",
        re.compile(r"([A-Za-z0-9_:]+)\s*\(\s*\)\s*\{\s*\1\s*\|\s*\1\s*&\s*\}\s*;\s*\1"),
    ),
    ("diskutil_erase", re.compile(r"\bdiskutil\s+erase(?:disk|volume)?\b", re.IGNORECASE)),
    ("csrutil_disable", re.compile(r"\bcsrutil\s+disable\b", re.IGNORECASE)),
    (
        "remote_pipe_exec",
        re.compile(
            r"\b(?:curl|wget)\b[^\n;|&]*\|\s*(?:env\s+|/(?:usr/)?bin/)?(?:sh|bash|zsh|dash|ksh|ash)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "remote_proc_subst_exec",
        re.compile(
            r"(?:^|[\s;|&])(?:\.|source|sh|bash|zsh|dash|ksh)\s*<\(\s*(?:curl|wget)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "remote_subshell_exec",
        re.compile(
            r"\b(?:(?:sh|bash|zsh|dash|ksh)\s+-[a-z]*c|eval)\s+[\"']?\$\(\s*(?:curl|wget)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "win_format_drive",
        re.compile(r"\bformat\s+(?:[a-z]:|/[a-z0-9:]+\s+[a-z]:)", re.IGNORECASE),
    ),
    (
        "win_del_fsq",
        re.compile(
            r"\b(?:del|erase)\b(?=[^\n|&;]*/f(?=\s|/|$))(?=[^\n|&;]*/s(?=\s|/|$))(?=[^\n|&;]*/q(?=\s|/|$))",
            re.IGNORECASE,
        ),
    ),
    ("win_rmdir_s", re.compile(r"\b(?:rmdir|rd)\s+(?:[^\n|&;]*\s)?/s(?=\s|/|$)", re.IGNORECASE)),
    ("win_diskpart", re.compile(r"\bdiskpart\b", re.IGNORECASE)),
    ("win_bcdedit", re.compile(r"\bbcdedit\b", re.IGNORECASE)),
    ("win_reg_delete", re.compile(r"\breg\s+delete\b", re.IGNORECASE)),
    ("win_vssadmin_delete", re.compile(r"\bvssadmin\s+delete\b", re.IGNORECASE)),
    (
        "win_powershell_encoded",
        re.compile(
            r"\b(?:powershell(?:\.exe)?|pwsh(?:\.exe)?)\b[^\n|&;]*\s-"
            r"(?:e|en|enc|enco|encod|encode|encoded|encodedcommand)\b",
            re.IGNORECASE,
        ),
    ),
    ("win_powershell_iex", re.compile(r"\b(?:Invoke-Expression|iex)\b", re.IGNORECASE)),
)


def match_hard_deny_shell(text: str) -> str | None:
    """Return the matched hard-deny rule name if `text` contains dangerous shell commands."""
    normalized = normalize_shell_obfuscation(text)
    if not normalized:
        return None
    for rule_name, pattern in HARD_DENY_PATTERNS:
        if pattern.search(normalized):
            return rule_name
    return None


# ---------------------------------------------------------------------------
# Always-Confirm Chords & Multilingual UI Semantic Risk Floor (Layer 2)
# ---------------------------------------------------------------------------

_KEY_ALIASES: dict[str, str] = {
    "command": "cmd",
    "meta": "cmd",
    "super": "cmd",
    "control": "ctrl",
    "opt": "option",
    "alt": "option",
    "return": "enter",
}

ALWAYS_CONFIRM_CHORDS: frozenset[frozenset[str]] = frozenset(
    {
        frozenset({"cmd", "backspace"}),
        frozenset({"cmd", "option", "backspace"}),
        frozenset({"shift", "delete"}),
        frozenset({"shift", "forwarddelete"}),
        frozenset({"cmd", "enter"}),
        frozenset({"ctrl", "enter"}),
    }
)

_HIGH_IMPACT_EN = (
    r"publish|deploy|release|send|submit|post|delete|remove|erase|trash|"
    r"pay|purchase|buy|checkout|order|transfer|authorize"
)
_HIGH_IMPACT_JA = (
    r"公開|投稿|配信|送信|提出|完全削除|削除|消去|ゴミ箱を空にする|"
    r"購入|決済|支払|注文確定|送金|承認"
)
SEMANTIC_RISK_FLOOR_RE = re.compile(
    rf"(?:\b(?:{_HIGH_IMPACT_EN})\b|(?:{_HIGH_IMPACT_JA}))",
    re.IGNORECASE,
)

DESTRUCTIVE_DELETE_RE = re.compile(
    r"(?:\b(?:delete|remove|erase|trash)\b|(?:完全削除|削除|消去|ゴミ箱を空にする))",
    re.IGNORECASE,
)

SAFE_UI_EXCEPTIONS_RE = re.compile(
    r"(?:\b(?:cancel|back|close|dismiss|save\s+draft|preview)\b|(?:キャンセル|戻る|閉じる|下書き|プレビュー))",
    re.IGNORECASE,
)

SENSITIVE_FIELD_RE = re.compile(
    r"(?:\b(?:password|passcode|secret|token|card|cvv|cvc|pin)\b|(?:パスワード|暗証番号|カード))",
    re.IGNORECASE,
)

_MAX_UI_TEXT_CHECK = 512


def _normalize_chord(keys: Sequence[str]) -> frozenset[str]:
    return frozenset(_KEY_ALIASES.get(k.strip().lower(), k.strip().lower()) for k in keys if k.strip())


def is_safe_ui_backout(label: str) -> bool:
    """Return True when a UI label clearly represents a safe back-out or draft/preview action."""
    cleaned = clean_ui_text(label, max_len=_MAX_UI_TEXT_CHECK)
    if not cleaned:
        return False
    if DESTRUCTIVE_DELETE_RE.search(cleaned):
        return False
    return bool(SAFE_UI_EXCEPTIONS_RE.search(cleaned))


def hits_ui_semantic_floor(
    label: str = "",
    help_text: str = "",
    dialog_context: str = "",
) -> str | None:
    """Return matched semantic risk token if UI metadata hits the EN/JA semantic risk floor."""
    cleaned_label = clean_ui_text(label, max_len=_MAX_UI_TEXT_CHECK)
    cleaned_help = clean_ui_text(help_text, max_len=_MAX_UI_TEXT_CHECK)
    cleaned_dialog = clean_ui_text(dialog_context, max_len=_MAX_UI_TEXT_CHECK)

    # Safe back-out / draft / preview buttons (e.g. "Cancel", "キャンセル", "下書き保存")
    # are allowed even inside confirmation dialogs.
    if cleaned_label and is_safe_ui_backout(cleaned_label):
        return None

    for field_text in (cleaned_label, cleaned_help, cleaned_dialog):
        if not field_text:
            continue
        match = SEMANTIC_RISK_FLOOR_RE.search(field_text)
        if match:
            return match.group(0)
    return None


def _is_sensitive_node(node: SceneNode | None) -> bool:
    if node is None:
        return False
    for raw in (node.label, node.help_text, node.dialog_context):
        cleaned = clean_ui_text(raw, max_len=_MAX_UI_TEXT_CHECK)
        if cleaned and SENSITIVE_FIELD_RE.search(cleaned):
            return True
    return False


def _has_control_or_newline(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or unicodedata.category(ch) == "Cc" for ch in text)


# ---------------------------------------------------------------------------
# 4-Layer SafetyGate
# ---------------------------------------------------------------------------


class SafetyGate:
    """4-layer Safety Gate enforcing hard-deny, semantic floor, 0ms fast-path, and decider fallback."""

    def __init__(
        self,
        *,
        confirm_threshold: float = 0.65,
        decider_timeout_s: float = 2.5,
        require_confirmations: bool = True,
    ) -> None:
        self.confirm_threshold = float(confirm_threshold)
        self.decider_timeout_s = float(decider_timeout_s)
        self.require_confirmations = bool(require_confirmations)

    def _confirm_or_bypass(self, reason: str, risk_score: float, matched_rule: str) -> SafetyVerdict:
        if not self.require_confirmations:
            return SafetyVerdict(
                decision="allow",
                reason=f"confirm_bypassed:{reason}",
                risk_score=risk_score,
                matched_rule=matched_rule,
            )
        return SafetyVerdict(
            decision="confirm",
            reason=reason,
            risk_score=risk_score,
            matched_rule=matched_rule,
        )

    def _offline_fail_closed(
        self,
        command: Command,
        target_node: SceneNode | None,
        focused_node: SceneNode | None,
        *,
        decider_failed: bool,
        failure_reason: str = "",
    ) -> SafetyVerdict:
        verb = command.verb
        if verb in {"open_app", "cli_bypass"}:
            return self._confirm_or_bypass(
                f"high_risk_verb:{verb}" + (f" ({failure_reason})" if failure_reason else ""),
                0.85,
                "fail_closed_high_risk_verb",
            )

        if _is_sensitive_node(target_node) or _is_sensitive_node(focused_node):
            return self._confirm_or_bypass(
                "sensitive_input_field",
                0.90,
                "sensitive_field_confirm",
            )

        if verb in {"click", "double", "scroll", "fill"} and target_node is None:
            return self._confirm_or_bypass(
                "unknown_target_node" + (f" ({failure_reason})" if failure_reason else ""),
                0.85,
                "fail_closed_unknown_target",
            )

        if verb == "type" and focused_node is None and not bool(command.meta.get("address_bar_focused")):
            return self._confirm_or_bypass(
                "unknown_focused_node" + (f" ({failure_reason})" if failure_reason else ""),
                0.80,
                "fail_closed_unknown_target",
            )

        if decider_failed:
            return self._confirm_or_bypass(
                f"decider_unavailable_fail_closed:{failure_reason}",
                0.80,
                "decider_fail_closed",
            )

        if target_node is not None and clean_ui_text(target_node.dialog_context, _MAX_UI_TEXT_CHECK):
            if not is_safe_ui_backout(target_node.label):
                return self._confirm_or_bypass(
                    "action_inside_dialog",
                    0.75,
                    "dialog_context_confirm",
                )

        return SafetyVerdict(
            decision="allow",
            reason="offline_safe_heuristic",
            risk_score=0.15,
            matched_rule="offline_allow",
        )

    async def evaluate(
        self,
        command: Command,
        target_node: SceneNode | None = None,
        focused_node: SceneNode | None = None,
        decider: Any = None,
        frame: Frame | None = None,
        platform: str = "macos",
    ) -> SafetyVerdict:
        """Evaluate a Command across all 4 safety layers."""
        # Non-mutating draw/noop commands are immediately allowed
        if command.is_draw_only() or command.verb in {"say", "wait", "move", "list_tabs", "switch_tab", "close_tab"}:
            return SafetyVerdict("allow", "non_mutating_command", 0.0, "draw_or_noop")

        # ------------------------------------------------------------------
        # Layer 1: Hard Deny (ALWAYS denies, even if require_confirmations=False)
        # ------------------------------------------------------------------
        if command.verb == "navigate":
            raw_url = (command.text or "").strip()
            low_url = raw_url.lower()
            if (
                not raw_url
                or _has_control_or_newline(raw_url)
                or low_url.startswith(("javascript:", "vbscript:", "data:", "file:"))
                or not low_url.startswith(("http://", "https://"))
            ):
                return SafetyVerdict(
                    decision="deny",
                    reason=f"blocked_unsafe_uri_scheme:{raw_url[:48]}",
                    risk_score=1.0,
                    matched_rule="hard_deny_uri_scheme",
                )
            return SafetyVerdict(
                decision="allow",
                reason="safe_http_navigate",
                risk_score=0.1,
                matched_rule="safe_http_navigate",
            )

        if command.verb == "new_tab":
            raw_url = (command.text or "").strip()
            if not raw_url or raw_url.lower() == "about:blank":
                return SafetyVerdict(
                    decision="allow",
                    reason="safe_blank_new_tab",
                    risk_score=0.05,
                    matched_rule="safe_http_new_tab",
                )
            low_url = raw_url.lower()
            if (
                _has_control_or_newline(raw_url)
                or low_url.startswith(("javascript:", "vbscript:", "data:", "file:"))
                or not low_url.startswith(("http://", "https://"))
            ):
                return SafetyVerdict(
                    decision="deny",
                    reason=f"blocked_unsafe_uri_scheme:{raw_url[:48]}",
                    risk_score=1.0,
                    matched_rule="hard_deny_uri_scheme",
                )
            return SafetyVerdict(
                decision="allow",
                reason="safe_http_new_tab",
                risk_score=0.1,
                matched_rule="safe_http_new_tab",
            )

        if command.verb in {"type", "fill", "cli_bypass"} and command.text:
            matched_shell = match_hard_deny_shell(command.text)
            if matched_shell is not None:
                return SafetyVerdict(
                    decision="deny",
                    reason=f"blocked_dangerous_shell:{matched_shell}",
                    risk_score=1.0,
                    matched_rule="hard_deny_shell",
                )

        if target_node is not None and target_node.risk == "deny":
            return SafetyVerdict(
                decision="deny",
                reason="target_node_marked_deny",
                risk_score=1.0,
                matched_rule="node_risk_deny",
            )

        # Fast-path for `focus` on any editable node (no state mutation)
        if command.verb == "focus" and target_node is not None and target_node.editable:
            return SafetyVerdict("allow", "editable_fast_path", 0.05, "fast_path")

        # ------------------------------------------------------------------
        # Layer 2: Always-Confirm Chords & Multilingual UI Semantic Risk Floor
        # ------------------------------------------------------------------
        if command.verb == "press":
            chord = _normalize_chord(command.keys)
            if chord in ALWAYS_CONFIRM_CHORDS:
                return self._confirm_or_bypass(
                    f"always_confirm_chord:{'+'.join(command.keys)}",
                    0.95,
                    "always_confirm_chord",
                )
            if chord == frozenset({"enter"}):
                is_safe_searchbox = (
                    (
                        focused_node is not None
                        and (
                            focused_node.role.lower() == "searchbox"
                            or is_browser_address_bar(focused_node.label, focused_node.automation_id)
                        )
                        and not clean_ui_text(focused_node.dialog_context, _MAX_UI_TEXT_CHECK)
                    )
                    or bool(command.meta.get("address_bar_focused"))
                )
                if not is_safe_searchbox:
                    return self._confirm_or_bypass(
                        "enter_outside_searchbox",
                        0.90,
                        "enter_submit_guard",
                    )

        if command.verb in {"type", "fill"} and command.text:
            if "\n" in command.text or "\r" in command.text:
                return self._confirm_or_bypass(
                    "multiline_text_may_submit",
                    0.90,
                    "multiline_submit_guard",
                )

        if target_node is not None:
            if target_node.risk == "confirm":
                return self._confirm_or_bypass(
                    "target_node_risk_confirm",
                    0.95,
                    "ui_semantic_floor",
                )
            semantic_hit = hits_ui_semantic_floor(
                label=target_node.label,
                help_text=target_node.help_text,
                dialog_context=target_node.dialog_context,
            )
            if semantic_hit is not None:
                return self._confirm_or_bypass(
                    f"ui_semantic_floor_hit:{semantic_hit}",
                    0.95,
                    "ui_semantic_floor",
                )
        elif command.target_query:
            semantic_hit = hits_ui_semantic_floor(label=command.target_query)
            if semantic_hit is not None:
                return self._confirm_or_bypass(
                    f"ui_semantic_floor_query_hit:{semantic_hit}",
                    0.95,
                    "ui_semantic_floor",
                )

        # ------------------------------------------------------------------
        # Layer 3: 0 ms Editable Fast-Path (ZERO network calls)
        # ------------------------------------------------------------------
        if (
            command.verb == "fill"
            and target_node is not None
            and target_node.editable
            and not _has_control_or_newline(command.text or "")
            and not clean_ui_text(target_node.dialog_context, _MAX_UI_TEXT_CHECK)
            and not _is_sensitive_node(target_node)
        ):
            return SafetyVerdict("allow", "editable_fast_path", 0.05, "fast_path")

        # Read-only focus on non-editable nodes does not mutate UI state
        if command.verb == "focus":
            return SafetyVerdict("allow", "non_mutating_focus", 0.05, "focus_read_only")

        # Non-destructive single navigation keys (no modifiers, never enter/delete/backspace)
        if command.verb == "press" and len(command.keys) == 1:
            single_key = _KEY_ALIASES.get(command.keys[0].strip().lower(), command.keys[0].strip().lower())
            if single_key in {
                "home",
                "end",
                "pageup",
                "page_up",
                "pagedown",
                "page_down",
                "up",
                "down",
                "left",
                "right",
                "esc",
                "escape",
            }:
                return SafetyVerdict("allow", f"safe_navigation_key:{single_key}", 0.05, "nav_key_fast_path")

        # ------------------------------------------------------------------
        # Layer 4: gemini-decision-1 Decider + Fail-Closed Timeout
        # ------------------------------------------------------------------
        if decider is not None:
            target_desc = (
                clean_ui_text(target_node.label, _MAX_UI_TEXT_CHECK)
                if target_node is not None
                else (command.target_query or command.target_id or "unknown")
            )
            question = DecisionQuestion(
                name="risk",
                kind="risk_score",
                prompt=(
                    f"Does this UI action on {platform} cause high-risk, destructive, or irreversible "
                    f"external side effects (such as publishing, sending, deleting, paying, or running "
                    f"dangerous system commands)? verb={command.verb!r}, "
                    f"target={target_desc!r}, text={clean_ui_text(command.text or '', 80)!r}"
                ),
            )
            frames = [frame] if frame is not None else ()
            try:
                sig = inspect.signature(decider.decide)
                if "timeout_s" in sig.parameters:
                    maybe_awaitable = decider.decide(
                        [question],
                        frames=frames,
                        timeout_s=self.decider_timeout_s,
                    )
                else:
                    maybe_awaitable = decider.decide([question], frames=frames)
                if inspect.isawaitable(maybe_awaitable):
                    raw_answers = await asyncio.wait_for(
                        maybe_awaitable,
                        timeout=self.decider_timeout_s,
                    )
                else:
                    raw_answers = maybe_awaitable

                answer: DecisionAnswer | None = None
                if isinstance(raw_answers, DecisionAnswer):
                    answer = raw_answers
                elif isinstance(raw_answers, Mapping):
                    answer = raw_answers.get("risk") or next(iter(raw_answers.values()), None)
                elif isinstance(raw_answers, Sequence):
                    for item in raw_answers:
                        if getattr(item, "name", None) == "risk":
                            answer = item
                            break
                    if answer is None and raw_answers:
                        answer = raw_answers[0]

                if answer is None:
                    return self._offline_fail_closed(
                        command,
                        target_node,
                        focused_node,
                        decider_failed=True,
                        failure_reason="empty_decider_response",
                    )

                prob = float(answer.probability)
                if prob >= self.confirm_threshold:
                    return self._confirm_or_bypass(
                        answer.reason or "decider_risk_above_threshold",
                        prob,
                        f"decider:{answer.via}",
                    )
                return SafetyVerdict(
                    decision="allow",
                    reason=answer.reason or "decider_low_risk",
                    risk_score=prob,
                    matched_rule=f"decider:{answer.via}",
                )
            except TimeoutError:
                return self._offline_fail_closed(
                    command,
                    target_node,
                    focused_node,
                    decider_failed=True,
                    failure_reason="timeout",
                )
            except Exception as exc:
                return self._offline_fail_closed(
                    command,
                    target_node,
                    focused_node,
                    decider_failed=True,
                    failure_reason=type(exc).__name__,
                )

        return self._offline_fail_closed(
            command,
            target_node,
            focused_node,
            decider_failed=False,
        )
