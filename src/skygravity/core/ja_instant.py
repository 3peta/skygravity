"""0ms deterministic Japanese instant command grammar for SkyGravity v0.3."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from .commands import CommandParseError, parse_command_line

JA_APP_ALIASES: dict[str, str] = {
    "メモ": "Notes",
    "めも": "Notes",
    "notes": "Notes",
    "計算機": "Calculator",
    "電卓": "Calculator",
    "calculator": "Calculator",
    "設定": "System Settings",
    "システム設定": "System Settings",
    "system settings": "System Settings",
    "カレンダー": "Calendar",
    "calendar": "Calendar",
    "メール": "Mail",
    "mail": "Mail",
    "ターミナル": "Terminal",
    "terminal": "Terminal",
    "ファインダー": "Finder",
    "finder": "Finder",
    "クローム": "Google Chrome",
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "サファリ": "Safari",
    "safari": "Safari",
    "スラック": "Slack",
    "slack": "Slack",
    "vscode": "Visual Studio Code",
    "vs code": "Visual Studio Code",
    "コード": "Visual Studio Code",
    "ノーション": "Notion",
    "notion": "Notion",
    "リマインダー": "Reminders",
    "reminders": "Reminders",
    "ミュージック": "Music",
    "music": "Music",
    "写真": "Photos",
    "photos": "Photos",
    "line": "LINE",
    "ライン": "LINE",
}

JA_CONFIRM_KEYWORDS: tuple[str, ...] = (
    "削除",
    "消去",
    "完全削除",
    "ゴミ箱",
    "送信",
    "投稿",
    "公開",
    "購入",
    "決済",
    "支払",
    "注文",
    "確定",
    "退会",
    "解約",
    "終了",
    "閉じ",
    "delete",
    "submit",
    "publish",
    "purchase",
    "pay",
    "send",
)

_LEADING_FILLERS_RE = re.compile(
    r"^(?:えー+と|えっと|あのー*|ねえ+|ねぇ+|ちょっと|すみません|すいません|おい|ねえねえ)[\s、,]+|"
    r"^(?:えー+と|えっと|あのー*|ねえ+|ねぇ+|すみません|すいません)(?=[^\s])"
)
_TRAILING_POLITE_RE = re.compile(
    r"(?:してください|して下さい|お願いします|お願い|してほしい|してほしいな|してくれる|してもらえる|"
    r"(?<!押)して|やって|ください|下さい|くださいね|ね|よ|かな)$"
)
_TRAILING_PUNCT_RE = re.compile(r"[。！？!?.,、]+$")
_QUOTE_BLOCK_RE = re.compile(r"(「[^」]*」|『[^』]*』|\"[^\"]*\")")

_COMPOUND_SPLIT_RE = re.compile(r"(?:してから|して次に|のあとに|のあと|して、)")

_STOP_RE = re.compile(
    r"^(?:ちょっと\s*)?(?:止まって|止めて|ストップ|キャンセル|やめて|中止|緊急停止|停止|stop)$",
    re.IGNORECASE,
)
_STANDBY_RE = re.compile(
    r"^(?:全部待機|全待機|すべて待機|青画面に戻(?:す|し)?|ボード(?:を)?リセット|リセット|クリア|standby)$",
    re.IGNORECASE,
)
_TILE_CUE_RE = re.compile(r"(?:並べ|整列|タイル表示|タイル配置|タイルに|画面に|枚並べ)")
_TILE_COUNT_RE = re.compile(r"([1-6])\s*(?:画面|枚|つ|ウィンドウ|ペイン)")

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_FORBIDDEN_SCHEME_RE = re.compile(r"\b(?:file|javascript|chrome|data|about|vbscript):", re.IGNORECASE)
_BARE_DOMAIN_RE = re.compile(
    r"(?<![A-Za-z0-9@./:-])([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.(?:com|jp|co\.jp|org|net|io|dev|ai|google|app)(?:/[^\s「」\"']*)?)",
    re.IGNORECASE,
)
_NAV_VERB_RE = re.compile(r"(?:開い|開け|開く|表示|移動|アクセス)")

_QUOTED_TYPE_RE = re.compile(r"^(?:「(.+)」|『(.+)』|\"(.+)\")\s*(?:と|って|を)?\s*(?:入力|打っ|打って|打ち|書い|書いて|タイプ)(?:て|る)?$")
_EN_TYPE_RE = re.compile(r'^type\s+"(.+)"$', re.IGNORECASE)

_QUOTED_CLICK_RE = re.compile(
    r"^(?:「([^」]+)」|『([^』]+)』|\"([^\"]+)\")\s*(?:ボタン|リンク)?\s*(?:を)?\s*(?:クリック|押し|押して|押す|タップ)(?:て|る)?$"
)
_LABEL_CLICK_RE = re.compile(
    r"^(.{1,32}?)\s*(?:ボタン|リンク)\s*(?:を)?\s*(?:クリック|押し|押して|押す|タップ)(?:て|る)?$"
)

_OPEN_APP_RE = re.compile(r"^(.{1,40}?)(?:を)?(?:開い|開いて|開け|開けて|開く|起動|立ち上げ)(?:て|る)?$")
_NON_APP_QUERY_WORDS = ("調べ", "比較", "まとめ", "教えて", "とは", "なぜ", "どう", "何", "おすすめ", "検索", "メリット", "デメリット")


@dataclass(frozen=True, slots=True)
class InstantMatch:
    """Result returned by the 0ms Japanese instant command matcher."""

    kind: str
    intent: str
    commands: tuple[str, ...] = ()
    needs_confirmation: bool = False
    thought_line: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


def _escape_dsl_quoted(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _validated_dsl(*lines: str) -> tuple[str, ...]:
    for line in lines:
        parse_command_line(line)
    return tuple(lines)


def _has_confirm_keyword(*texts: str) -> bool:
    for text in texts:
        low = text.lower()
        for kw in JA_CONFIRM_KEYWORDS:
            if kw in low:
                return True
    return False


def _validate_http_url(raw: str) -> str | None:
    cleaned = raw.strip().rstrip("。！？!?.,、」』\"")
    if not cleaned:
        return None
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        return None
    return cleaned


def normalize_ja_utterance(text: str) -> str:
    """Normalize Japanese utterance via NFKC while preserving quoted literal content."""
    if not text:
        return ""
    s = str(text).strip()
    if not s:
        return ""

    # Protect quoted substrings before NFKC so literal punctuation inside quotes stays intact.
    placeholders: list[str] = []

    def _stash(match: re.Match[str]) -> str:
        placeholders.append(match.group(0))
        return f"\x00Q{len(placeholders) - 1}\x00"

    protected = _QUOTE_BLOCK_RE.sub(_stash, s)
    protected = unicodedata.normalize("NFKC", protected)
    protected = re.sub(r"\s+", " ", protected).strip()

    for _ in range(3):
        prev = protected
        protected = _TRAILING_PUNCT_RE.sub("", protected).strip()
        protected = _LEADING_FILLERS_RE.sub("", protected).strip()
        protected = _TRAILING_POLITE_RE.sub("", protected).strip()
        if protected == prev:
            break

    protected = _TRAILING_PUNCT_RE.sub("", protected).strip()
    for idx, original in enumerate(placeholders):
        protected = protected.replace(f"\x00Q{idx}\x00", original)
    return protected.strip()


def _parse_single_ja(
    raw_text: str,
    *,
    platform: str = "macos",
    last_scroll: tuple[int, int] | None = None,
) -> InstantMatch | None:
    norm = normalize_ja_utterance(raw_text)
    if not norm:
        return None
    low = norm.lower()
    is_mac = (platform or "macos").strip().lower() in {"macos", "darwin"}
    mod = "cmd" if is_mac else "ctrl"

    # 1. Emergency stop
    if _STOP_RE.match(norm):
        return InstantMatch(
            kind="stop",
            intent="emergency_stop",
            commands=(),
            needs_confirmation=False,
            thought_line="すぐ止めるね！",
        )

    # 2. Standby / reset board
    if _STANDBY_RE.match(norm):
        return InstantMatch(
            kind="standby_all",
            intent="standby_all",
            commands=(),
            needs_confirmation=False,
            thought_line="全スロット待機に戻すよ",
        )

    # 2.5. Explicit quoted type / click must precede keyword substring matchers (e.g. tile).
    m_type = _QUOTED_TYPE_RE.match(norm) or _EN_TYPE_RE.match(norm)
    if m_type:
        payload = next((g for g in m_type.groups() if g is not None), "")
        if payload:
            try:
                cmds = _validated_dsl(f'type "{_escape_dsl_quoted(payload)}"')
                return InstantMatch("dsl", "type", cmds, False, "文字を入力するね")
            except CommandParseError:
                return None

    m_qclick = _QUOTED_CLICK_RE.match(norm)
    if m_qclick:
        target = next((g for g in m_qclick.groups() if g is not None), "").strip()
        if target:
            needs_conf = _has_confirm_keyword(target, raw_text)
            try:
                cmds = _validated_dsl(f'click @"{_escape_dsl_quoted(target)}"')
                return InstantMatch(
                    "dsl",
                    "click",
                    cmds,
                    needs_conf,
                    "確認してから押すね" if needs_conf else f"「{target[:12]}」押すよ",
                )
            except CommandParseError:
                return None

    # 3. Tiled window arrangement
    if _TILE_CUE_RE.search(norm) and any(
        tok in norm for tok in ("右半分", "左半分", "画面半分", "全画面", "フルスクリーン", "タイル", "画面", "枚並べ", "3分の2")
    ):
        region = "right_half"
        if "左半分" in norm:
            region = "left_half"
        elif "全画面" in norm or "フルスクリーン" in norm:
            region = "full"
        elif "3分の2" in norm or "2/3" in norm:
            region = "right_two_thirds"
        count: int | None = None
        m_cnt = _TILE_COUNT_RE.search(norm)
        if m_cnt:
            count = max(1, min(6, int(m_cnt.group(1))))
        meta: dict[str, Any] = {"region": region, "layout": "auto"}
        if count is not None:
            meta["count"] = count
        return InstantMatch(
            kind="tile",
            intent="tile_layout",
            commands=(),
            needs_confirmation=False,
            thought_line="ウィンドウを整列するよ！",
            meta=meta,
        )

    # 4. Directional scroll (must precede bare repeat matcher so "もうちょい下" matches scroll)
    if norm in {"一番上", "先頭へ", "先頭", "ページ先頭", "トップへ", "top"}:
        cmd = "press cmd+up" if is_mac else "press home"
        return InstantMatch("dsl", "scroll_top", _validated_dsl(cmd), False, "一番上へジャンプ！")
    if norm in {"一番下", "末尾へ", "末尾", "ページ末尾", "ボトムへ", "bottom"}:
        cmd = "press cmd+down" if is_mac else "press end"
        return InstantMatch("dsl", "scroll_bottom", _validated_dsl(cmd), False, "一番下へジャンプ！")

    if re.match(r"^(?:大きく|もっと|ずっと|ぐっと)(?:下に?スクロール|下[にへ]?)$", norm):
        return InstantMatch("dsl", "scroll_down", _validated_dsl("scroll 0 -10"), False, "大きく下にスクロールするよ")
    if re.match(r"^(?:少し|もう少し|ちょっと|もうちょい)(?:下に?スクロール|下[にへ]?)$", norm):
        return InstantMatch("dsl", "scroll_down", _validated_dsl("scroll 0 -3"), False, "ちょっと下に動かすね")
    if re.match(r"^(?:下に?スクロール|下[にへ]|scroll\s+down)$", norm, re.IGNORECASE):
        return InstantMatch("dsl", "scroll_down", _validated_dsl("scroll 0 -5"), False, "下にスクロールするよ")

    if re.match(r"^(?:大きく|もっと|ずっと|ぐっと)(?:上に?スクロール|上[にへ]?)$", norm):
        return InstantMatch("dsl", "scroll_up", _validated_dsl("scroll 0 10"), False, "大きく上にスクロールするよ")
    if re.match(r"^(?:少し|もう少し|ちょっと|もうちょい)(?:上に?スクロール|上[にへ]?)$", norm):
        return InstantMatch("dsl", "scroll_up", _validated_dsl("scroll 0 3"), False, "ちょっと上に戻すね")
    if re.match(r"^(?:上に?スクロール|上[にへ]|scroll\s+up)$", norm, re.IGNORECASE):
        return InstantMatch("dsl", "scroll_up", _validated_dsl("scroll 0 5"), False, "上にスクロールするよ")

    if re.match(r"^(?:左に?スクロール|左へ|scroll\s+left)$", norm, re.IGNORECASE):
        return InstantMatch("dsl", "scroll_left", _validated_dsl("scroll -5 0"), False, "左にスクロールするよ")
    if re.match(r"^(?:右に?スクロール|右へ|scroll\s+right)$", norm, re.IGNORECASE):
        return InstantMatch("dsl", "scroll_right", _validated_dsl("scroll 5 0"), False, "右にスクロールするよ")

    if last_scroll is not None and norm in {"もう一回", "もう一度", "もうちょい", "さっきのもう一回"}:
        dx, dy = last_scroll
        if norm == "もうちょい":
            def _half(v: int) -> int:
                if v == 0:
                    return 0
                mag = max(1, abs(v) // 2)
                return mag if v > 0 else -mag
            dx, dy = _half(dx), _half(dy)
        return InstantMatch(
            "dsl",
            "scroll_repeat",
            _validated_dsl(f"scroll {dx} {dy}"),
            False,
            "もう一回スクロールするね",
        )

    # 5. Tabs & browser navigation
    if norm in {"次のタブ", "右のタブ", "next tab"} or low == "next tab":
        return InstantMatch("dsl", "next_tab", _validated_dsl("press ctrl+tab"), False, "次のタブへ移るよ")
    if norm in {"前のタブ", "左のタブ", "prev tab", "previous tab"}:
        return InstantMatch("dsl", "prev_tab", _validated_dsl("press ctrl+shift+tab"), False, "前のタブに戻るよ")
    if norm in {"新しいタブ", "新規タブ", "タブを開", "タブを開い", "タブを開いて", "new tab"}:
        return InstantMatch("dsl", "new_tab", _validated_dsl("new_tab"), False, "新しいタブを開くよ")
    if re.match(r"^(?:この)?タブ(?:を)?閉じ(?:て|る)?$", norm) or low == "close tab":
        return InstantMatch("dsl", "close_tab", _validated_dsl("close_tab"), True, "タブ閉じても大丈夫？")

    if norm in {"戻って", "戻る", "前のページ", "ブラウザバック", "back"}:
        cmd = "press cmd+leftbracket" if is_mac else "press alt+left"
        return InstantMatch("dsl", "nav_back", _validated_dsl(cmd), False, "前のページに戻るよ")
    if norm in {"進んで", "進む", "次のページ", "forward"}:
        cmd = "press cmd+rightbracket" if is_mac else "press alt+right"
        return InstantMatch("dsl", "nav_forward", _validated_dsl(cmd), False, "次のページへ進むよ")
    if norm in {"リロード", "再読み込み", "ページ更新", "更新", "reload", "refresh"}:
        return InstantMatch("dsl", "reload", _validated_dsl(f"press {mod}+r"), False, "ページを再読み込みするよ")
    if norm in {"ページ内検索", "検索バー", "検索窓", "find"}:
        return InstantMatch("dsl", "find", _validated_dsl(f"press {mod}+f"), False, "ページ内検索を開くよ")
    if norm in {"拡大", "ズームイン", "zoom in"}:
        return InstantMatch("dsl", "zoom_in", _validated_dsl(f"press {mod}+="), False, "表示を拡大するよ")
    if norm in {"縮小", "ズームアウト", "zoom out"}:
        return InstantMatch("dsl", "zoom_out", _validated_dsl(f"press {mod}+-"), False, "表示を縮小するよ")
    if norm in {"元のサイズ", "ズームリセット", "等倍", "actual size"}:
        return InstantMatch("dsl", "zoom_reset", _validated_dsl(f"press {mod}+0"), False, "元のサイズに戻すよ")

    # 6. Editing shortcuts
    edit_map: dict[str, tuple[str, str, str]] = {
        "コピー": ("copy", f"press {mod}+c", "コピーしたよ"),
        "貼り付け": ("paste", f"press {mod}+v", "貼り付けるよ"),
        "ペースト": ("paste", f"press {mod}+v", "貼り付けるよ"),
        "切り取り": ("cut", f"press {mod}+x", "切り取るよ"),
        "カット": ("cut", f"press {mod}+x", "切り取るよ"),
        "全選択": ("select_all", f"press {mod}+a", "全部選択するよ"),
        "すべて選択": ("select_all", f"press {mod}+a", "全部選択するよ"),
        "元に戻す": ("undo", f"press {mod}+z", "ひとつ元に戻すよ"),
        "アンドゥ": ("undo", f"press {mod}+z", "ひとつ元に戻すよ"),
        "やり直し": ("redo", "press cmd+shift+z" if is_mac else "press ctrl+y", "やり直すよ"),
        "リドゥ": ("redo", "press cmd+shift+z" if is_mac else "press ctrl+y", "やり直すよ"),
        "保存": ("save", f"press {mod}+s", "保存するよ"),
        "エンター": ("enter", "press enter", "Enterを押すよ"),
        "決定": ("enter", "press enter", "Enterを押すよ"),
    }
    if norm in edit_map:
        intent, cmd, thought = edit_map[norm]
        return InstantMatch("dsl", intent, _validated_dsl(cmd), False, thought)

    # 7. URL navigation (reject non-HTTP(S) schemes outright)
    if _FORBIDDEN_SCHEME_RE.search(norm):
        return None
    m_url = _URL_RE.search(norm)
    if m_url and (_NAV_VERB_RE.search(norm) or norm == m_url.group(0)):
        valid_url = _validate_http_url(m_url.group(0))
        if valid_url is None:
            return None
        try:
            cmds = _validated_dsl(f'navigate "{_escape_dsl_quoted(valid_url)}"')
            return InstantMatch("dsl", "navigate", cmds, False, "そのページを開くね！")
        except CommandParseError:
            return None
    m_dom = _BARE_DOMAIN_RE.search(norm)
    if m_dom and _NAV_VERB_RE.search(norm):
        valid_url = _validate_http_url(f"https://{m_dom.group(1)}")
        if valid_url is not None:
            try:
                cmds = _validated_dsl(f'navigate "{_escape_dsl_quoted(valid_url)}"')
                return InstantMatch("dsl", "navigate", cmds, False, "サイトを開くね！")
            except CommandParseError:
                return None

    # 8. Unquoted label click (quoted clicks are handled earlier in step 2.5)
    m_lclick = _LABEL_CLICK_RE.match(norm)
    if m_lclick:
        target = m_lclick.group(1).strip()
        if target and not any(w in target for w in ("調べ", "検索して", "比較")):
            needs_conf = _has_confirm_keyword(target, raw_text)
            try:
                cmds = _validated_dsl(f'click @"{_escape_dsl_quoted(target)}"')
                return InstantMatch(
                    "dsl",
                    "click",
                    cmds,
                    needs_conf,
                    "確認してから押すね" if needs_conf else f"「{target[:12]}」押すよ",
                )
            except CommandParseError:
                return None

    # 9. Open app
    m_open = _OPEN_APP_RE.match(norm)
    if m_open:
        raw_target = m_open.group(1).strip().strip("「」『』\"")
        if raw_target and len(raw_target) <= 24 and not any(w in raw_target for w in _NON_APP_QUERY_WORDS):
            alias_hit = JA_APP_ALIASES.get(raw_target.lower()) or JA_APP_ALIASES.get(raw_target)
            if alias_hit or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .+-]{0,23}", raw_target):
                resolved = alias_hit or raw_target
                try:
                    cmds = _validated_dsl(f'open_app "{_escape_dsl_quoted(resolved)}"')
                    return InstantMatch("dsl", "open_app", cmds, False, f"{resolved[:14]} を開くね")
                except CommandParseError:
                    return None

    return None


def _split_compound_outside_quotes(raw: str) -> list[str] | None:
    """Split on compound separators outside quoted literals; return None if none exist."""
    placeholders: list[str] = []

    def _stash(match: re.Match[str]) -> str:
        placeholders.append(match.group(0))
        return f"\x00Q{len(placeholders) - 1}\x00"

    protected = _QUOTE_BLOCK_RE.sub(_stash, raw)
    if not _COMPOUND_SPLIT_RE.search(protected):
        return None
    segments: list[str] = []
    for part in _COMPOUND_SPLIT_RE.split(protected):
        restored = part
        for idx, original in enumerate(placeholders):
            restored = restored.replace(f"\x00Q{idx}\x00", original)
        segments.append(restored.strip())
    return segments


def parse_ja_instant(
    text: str,
    *,
    platform: str = "macos",
    last_scroll: tuple[int, int] | None = None,
) -> InstantMatch | None:
    """Parse a Japanese utterance into a 0ms InstantMatch, or None to defer to the LLM planner."""
    raw = str(text or "").strip()
    if not raw:
        return None

    # Validate compound segments outside quotes BEFORE any permissive single-command match.
    compound_parts = _split_compound_outside_quotes(raw)
    if compound_parts is not None:
        if any(not p for p in compound_parts) or not (2 <= len(compound_parts) <= 3):
            return None
        matched: list[InstantMatch] = []
        for part in compound_parts:
            sub = _parse_single_ja(part, platform=platform, last_scroll=last_scroll)
            if sub is None or sub.kind != "dsl":
                return None
            matched.append(sub)
        all_cmds = tuple(cmd for m in matched for cmd in m.commands)
        needs_conf = any(m.needs_confirmation for m in matched)
        return InstantMatch(
            kind="dsl",
            intent="compound",
            commands=all_cmds,
            needs_confirmation=needs_conf,
            thought_line="順番にまとめてやるね！",
        )

    return _parse_single_ja(raw, platform=platform, last_scroll=last_scroll)


__all__ = [
    "InstantMatch",
    "JA_APP_ALIASES",
    "JA_CONFIRM_KEYWORDS",
    "normalize_ja_utterance",
    "parse_ja_instant",
]
