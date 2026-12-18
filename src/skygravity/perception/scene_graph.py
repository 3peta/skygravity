"""Live UI Scene Graph, cross-platform role canonicalization, risk classification, and delta tracking."""

from __future__ import annotations

import hashlib
import re
import time
from typing import Any, Sequence

from skygravity.core.contracts import (
    MAX_VALUE_LEN,
    BBoxPx,
    Command,
    Frame,
    Observation,
    RawAXNode,
    SceneDelta,
    SceneNode,
    VerifyVerdict,
    clean_ui_text,
    is_browser_address_bar,
)

CANONICAL_ROLES = frozenset(
    {
        "button",
        "textbox",
        "searchbox",
        "checkbox",
        "combobox",
        "link",
        "menuitem",
        "tab",
        "heading",
        "static",
        "canvas",
    }
)

_ROLE_MAP: dict[str, tuple[str, bool]] = {
    # Canonical roles
    "button": ("button", False),
    "textbox": ("textbox", True),
    "searchbox": ("searchbox", True),
    "checkbox": ("checkbox", False),
    "combobox": ("combobox", False),
    "link": ("link", False),
    "menuitem": ("menuitem", False),
    "tab": ("tab", False),
    "heading": ("heading", False),
    "static": ("static", False),
    "canvas": ("canvas", False),
    # macOS NSAccessibility (AX*)
    "axbutton": ("button", False),
    "axradiobutton": ("button", False),
    "axdisclosuretriangle": ("button", False),
    "axincrementor": ("button", False),
    "axtextfield": ("textbox", True),
    "axtextarea": ("textbox", True),
    "axsecuretextfield": ("textbox", True),
    "axsearchfield": ("searchbox", True),
    "axcheckbox": ("checkbox", False),
    "axswitch": ("checkbox", False),
    "axcombobox": ("combobox", False),
    "axpopupbutton": ("combobox", False),
    "axmenubutton": ("button", False),
    "axlink": ("link", False),
    "axmenuitem": ("menuitem", False),
    "axmenubaritem": ("menuitem", False),
    "axtab": ("tab", False),
    "axtabbutton": ("tab", False),
    "axheading": ("heading", False),
    "axstatictext": ("static", False),
    "aximage": ("static", False),
    "axgroup": ("static", False),
    "axwebarea": ("static", False),
    "axcanvas": ("canvas", False),
    # Windows UIAutomation (*Control)
    "buttoncontrol": ("button", False),
    "splitbuttoncontrol": ("button", False),
    "radiobuttoncontrol": ("button", False),
    "editcontrol": ("textbox", True),
    "documentcontrol": ("textbox", True),
    "searchboxcontrol": ("searchbox", True),
    "checkboxcontrol": ("checkbox", False),
    "comboboxcontrol": ("combobox", False),
    "hyperlinkcontrol": ("link", False),
    "menuitemcontrol": ("menuitem", False),
    "tabitemcontrol": ("tab", False),
    "headercontrol": ("heading", False),
    "headeritemcontrol": ("heading", False),
    "textcontrol": ("static", False),
    "imagecontrol": ("static", False),
    "panecontrol": ("static", False),
    "groupcontrol": ("static", False),
    "customcontrol": ("canvas", False),
    "canvascontrol": ("canvas", False),
    # Linux AT-SPI2
    "push button": ("button", False),
    "toggle button": ("button", False),
    "radio button": ("button", False),
    "text": ("textbox", True),
    "entry": ("textbox", True),
    "password text": ("textbox", True),
    "search": ("searchbox", True),
    "search entry": ("searchbox", True),
    "check box": ("checkbox", False),
    "check menu item": ("checkbox", False),
    "combo box": ("combobox", False),
    "link": ("link", False),
    "hyperlink": ("link", False),
    "menu item": ("menuitem", False),
    "page tab": ("tab", False),
    "heading": ("heading", False),
    "label": ("static", False),
    "static text": ("static", False),
    "panel": ("static", False),
    "filler": ("static", False),
    "drawing area": ("canvas", False),
}

_CONFIRM_EN_RE = re.compile(
    r"\b(?:publish|deploy|send|submit|delete|erase|remove|pay|purchase|buy|checkout)\b",
    re.IGNORECASE,
)
_CONFIRM_JA_TERMS = ("公開", "投稿", "送信", "削除", "消去", "購入", "決済", "支払", "承認")

_SAFE_BACKOUT_EN_RE = re.compile(
    r"\b(?:cancel|close|save\s+draft)\b",
    re.IGNORECASE,
)
_SAFE_BACKOUT_JA_TERMS = ("キャンセル", "戻る", "閉じる", "下書き")

_INTERACTIVE_MUTATING_ROLES = frozenset({"button", "link", "menuitem", "checkbox", "combobox"})
_SAFE_PASSIVE_ROLES = frozenset({"textbox", "searchbox", "tab", "heading", "static", "canvas"})


def canonicalize_role(raw_role: str) -> tuple[str, bool]:
    """Map macOS AX, Windows UIA, and Linux AT-SPI2 roles to (canonical_role, is_editable)."""
    key = " ".join((raw_role or "").strip().lower().replace("_", " ").split())
    if not key:
        return ("static", False)

    direct = _ROLE_MAP.get(key)
    if direct is not None:
        return direct

    compact = key.replace(" ", "")
    direct_compact = _ROLE_MAP.get(compact)
    if direct_compact is not None:
        return direct_compact

    if "search" in key:
        return ("searchbox", True)
    if "canvas" in key or "drawing" in key:
        return ("canvas", False)
    if "heading" in key or "header" in key:
        return ("heading", False)
    if "menuitem" in compact or "menu item" in key:
        return ("menuitem", False)
    if "checkbox" in compact or "check box" in key:
        return ("checkbox", False)
    if "combobox" in compact or "combo box" in key:
        return ("combobox", False)
    if "link" in key:
        return ("link", False)
    if "tab" in key:
        return ("tab", False)
    if "button" in key:
        return ("button", False)
    if "edit" in key or "textfield" in compact or "textarea" in compact or "entry" in key:
        return ("textbox", True)
    return ("static", False)


def _matches_any(text: str, en_re: re.Pattern[str], ja_terms: tuple[str, ...]) -> bool:
    if not text:
        return False
    if en_re.search(text):
        return True
    return any(term in text for term in ja_terms)


_ARTICLE_LINK_SEPARATORS: tuple[str, ...] = (" - ", " | ", "｜", " — ", " – ")
_ARTICLE_MENU_BUTTON_SEPARATORS: tuple[str, ...] = (" - ", " : ", "：", " | ", "｜", " — ", " – ")
_SAFE_MENU_BUTTON_PREFIXES: frozenset[str] = frozenset(
    {
        "もっと見る",
        "詳細",
        "その他",
        "メニュー",
        "オプション",
        "more",
        "more options",
        "options",
        "menu",
        "details",
        "actions",
    }
)


def _is_article_headline_link(label: str) -> bool:
    """Return True when a hyperlink label looks like an article/news headline rather than a short action control."""
    if len(label) > 24:
        return True
    if len(label) >= 16 and any(sep in label for sep in _ARTICLE_LINK_SEPARATORS):
        return True
    return False


def _is_article_menu_button(label: str) -> bool:
    """Return True for overflow/more menu buttons carrying an article title (e.g. 'もっと見る - <headline>')."""
    for sep in _ARTICLE_MENU_BUTTON_SEPARATORS:
        if sep in label:
            head, tail = label.split(sep, 1)
            head_clean = head.strip().lower()
            tail_clean = tail.strip()
            if head_clean in _SAFE_MENU_BUTTON_PREFIXES and (
                len(tail_clean) >= 16 or _is_article_headline_link(tail_clean)
            ):
                return True
    return False


def classify_node_risk(label: str, role: str, dialog_context: str = "") -> str:
    """Classify UI node action risk as 'confirm', 'mutating', or 'safe'."""
    canon_role, _ = canonicalize_role(role)
    clean_label = clean_ui_text(label)
    clean_dialog = clean_ui_text(dialog_context)

    if canon_role in _SAFE_PASSIVE_ROLES:
        return "safe"

    is_backout = _matches_any(clean_label, _SAFE_BACKOUT_EN_RE, _SAFE_BACKOUT_JA_TERMS)
    if not is_backout:
        if _matches_any(clean_dialog, _CONFIRM_EN_RE, _CONFIRM_JA_TERMS):
            return "confirm"
        if _matches_any(clean_label, _CONFIRM_EN_RE, _CONFIRM_JA_TERMS):
            if not (
                (canon_role == "link" and _is_article_headline_link(clean_label))
                or (canon_role == "button" and _is_article_menu_button(clean_label))
            ):
                return "confirm"

    if canon_role in _INTERACTIVE_MUTATING_ROLES:
        return "mutating"
    return "safe"


def make_stable_node_id(raw: RawAXNode) -> str:
    """Build deterministic hash ID `e_<8hex>` independent of reading-order indices."""
    canon_role, _ = canonicalize_role(raw.role or raw.raw_role)
    clean_label = clean_ui_text(raw.label)
    identity = clean_ui_text(raw.automation_id) or clean_ui_text(raw.path) or clean_label
    payload = f"{raw.window_id}|{canon_role}|{identity}"
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:8]
    return f"e_{digest}"


def _node_priority_key(node: SceneNode, idx: int) -> tuple[int, int]:
    if node.focused:
        tier = 0
    elif node.editable:
        tier = 1
    elif node.enabled and node.role in _INTERACTIVE_MUTATING_ROLES:
        tier = 2
    elif node.role == "heading":
        tier = 3
    else:
        tier = 4
    return (tier, idx)


def _wire_patch(old_wire: dict[str, Any], new_wire: dict[str, Any]) -> dict[str, Any] | None:
    patch: dict[str, Any] = {"id": new_wire["id"]}
    for key, val in new_wire.items():
        if key == "id":
            continue
        if old_wire.get(key) != val:
            patch[key] = val

    for key in old_wire:
        if key == "id" or key in new_wire:
            continue
        if key == "focused":
            patch["focused"] = False
        elif key == "enabled":
            patch["enabled"] = True
        elif key in {"value", "dialog"}:
            patch[key] = ""
        elif key == "risk":
            patch["risk"] = "safe"
        elif key == "source":
            patch["source"] = "ax"
        else:
            patch[key] = None

    return patch if len(patch) > 1 else None


class SceneGraph:
    """Live UI Scene Graph with deterministic IDs, partial deltas, scroll debounce, and local verification."""

    def __init__(self) -> None:
        self.rev: int = 0
        self.nodes: dict[str, SceneNode] = {}
        self.app_name: str = ""
        self.window_title: str = ""
        self.page_url: str = ""
        self.focused_id: str | None = None
        self.screen_size: tuple[int, int] = (0, 0)

        self._last_emit_time: float = 0.0
        self._last_emitted_wire: dict[str, dict[str, Any]] = {}
        self._last_emitted_app: str = ""
        self._last_emitted_window: str = ""
        self._last_emitted_focused: str | None = None
        self._pending_scroll: bool = False
        self._last_visual_dhash: int = 0

    def clear_visual_nodes(self) -> int:
        """Remove all visually grounded (`source == 'visual'`) nodes and reset visual dHash."""
        visual_ids = [nid for nid, node in self.nodes.items() if node.source == "visual"]
        for nid in visual_ids:
            del self.nodes[nid]
        self._last_visual_dhash = 0
        return len(visual_ids)

    def get_node(self, node_id: str) -> SceneNode | None:
        if not node_id:
            return None
        nid = node_id[1:] if node_id.startswith("#") else node_id
        return self.nodes.get(nid)

    def _compute_wire_diff(
        self,
        prev_wire: dict[str, dict[str, Any]],
        cur_nodes: dict[str, SceneNode],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
        cur_wire = {nid: node.to_wire_dict() for nid, node in cur_nodes.items()}
        added = [cur_wire[nid] for nid in cur_wire if nid not in prev_wire]
        removed = [nid for nid in prev_wire if nid not in cur_wire]
        updated: list[dict[str, Any]] = []
        for nid, nw in cur_wire.items():
            ow = prev_wire.get(nid)
            if ow is not None:
                patch = _wire_patch(ow, nw)
                if patch is not None:
                    updated.append(patch)
        return added, updated, removed

    @staticmethod
    def _is_scroll_only_update(
        added: list[dict[str, Any]],
        updated: list[dict[str, Any]],
        removed: list[str],
    ) -> bool:
        if added or removed or not updated:
            return False
        return all(set(patch.keys()) == {"id", "norm_box"} for patch in updated)

    def _commit_emission(
        self,
        ts: float,
        app_name: str,
        window_title: str,
        focused_id: str | None,
    ) -> None:
        self._last_emit_time = ts
        self._last_emitted_wire = {nid: node.to_wire_dict() for nid, node in self.nodes.items()}
        self._last_emitted_app = app_name
        self._last_emitted_window = window_title
        self._last_emitted_focused = focused_id
        self._pending_scroll = False

    def ingest_ax(
        self,
        raw_nodes: Sequence[RawAXNode],
        screen_size: tuple[int, int],
        app_name: str = "",
        window_title: str = "",
        now: float | None = None,
        scroll_debounce_s: float = 0.10,
        canvas_dirty_rect: BBoxPx | None = None,
        max_nodes: int = 120,
        dhash: int = 0,
        page_url: str = "",
    ) -> SceneDelta:
        ts = time.monotonic() if now is None else float(now)
        sw, sh = int(screen_size[0]), int(screen_size[1])
        self.screen_size = (sw, sh)

        raw_app = next((r.app_name for r in raw_nodes if r.app_name), "")
        raw_win = next((r.window_title for r in raw_nodes if r.window_title), "")
        raw_page_url = next((r.page_url for r in raw_nodes if r.page_url), "") or str(page_url or "").strip()
        eff_app = app_name or raw_app or self.app_name
        eff_win = window_title or raw_win or self.window_title

        app_switched = self.rev > 0 and bool(eff_app) and bool(self._last_emitted_app) and (eff_app != self._last_emitted_app)

        built_nodes: list[SceneNode] = []
        seen_counts: dict[str, int] = {}

        for raw in raw_nodes:
            if not raw.bbox_px.intersects_viewport(sw, sh):
                continue

            canon_role, role_editable = canonicalize_role(raw.role or raw.raw_role)
            clean_label = clean_ui_text(raw.label)
            clean_value = clean_ui_text(raw.value, max_len=MAX_VALUE_LEN)

            if canon_role == "static" and not clean_label and not clean_value and not raw.focused:
                continue

            base_id = make_stable_node_id(raw)
            count = seen_counts.get(base_id, 0) + 1
            seen_counts[base_id] = count
            nid = base_id if count == 1 else f"{base_id}_{count}"

            editable = bool(raw.editable or role_editable)
            if editable and is_browser_address_bar(clean_label, raw.automation_id):
                canon_role = "searchbox"
            dialog_ctx = clean_ui_text(raw.dialog_context, max_len=MAX_VALUE_LEN)
            risk = classify_node_risk(clean_label, canon_role, dialog_ctx)
            norm_box = raw.bbox_px.to_norm1000(sw, sh)

            node = SceneNode(
                id=nid,
                role=canon_role,
                label=clean_label,
                norm_box=norm_box,
                bbox_px=raw.bbox_px,
                value=clean_value,
                editable=editable,
                enabled=bool(raw.enabled),
                focused=bool(raw.focused),
                risk=risk,
                source="ax",
                raw_role=raw.raw_role or raw.role,
                help_text=clean_ui_text(raw.help_text),
                dialog_context=dialog_ctx,
                window_title=raw.window_title or eff_win,
                app_name=raw.app_name or eff_app,
                pid=raw.pid,
                window_id=raw.window_id,
                native_handle=raw.native_handle,
                automation_id=raw.automation_id,
                page_url=raw.page_url,
                landmark=raw.landmark,
            )
            built_nodes.append(node)

        if max_nodes > 0 and len(built_nodes) > max_nodes:
            indexed = sorted(
                enumerate(built_nodes),
                key=lambda item: _node_priority_key(item[1], item[0]),
            )
            kept_indices = {idx for idx, _ in indexed[:max_nodes]}
            built_nodes = [node for idx, node in enumerate(built_nodes) if idx in kept_indices]

        new_nodes: dict[str, SceneNode] = {node.id: node for node in built_nodes}

        # Preserve visual nodes ONLY when app, window/tab title, page_url, and frame dHash all stay unchanged
        preserve_visual = (
            not app_switched
            and eff_app == self.app_name
            and eff_win == self.window_title
            and ((not raw_page_url and not self.page_url) or (raw_page_url == self.page_url))
            and not (
                dhash
                and self._last_visual_dhash
                and bin(int(dhash) ^ int(self._last_visual_dhash)).count("1") > 6
            )
        )
        if preserve_visual:
            for nid, existing in self.nodes.items():
                if existing.source == "visual" and nid not in new_nodes:
                    new_nodes[nid] = existing
        else:
            self._last_visual_dhash = 0

        new_focused_id = next((n.id for n in built_nodes if n.focused), None)

        # Always update live local state immediately so click coordinates are fresh
        self.nodes = new_nodes
        self.app_name = eff_app
        self.window_title = eff_win
        if raw_page_url:
            self.page_url = raw_page_url
        elif app_switched:
            self.page_url = ""
        self.focused_id = new_focused_id

        added, updated, removed = self._compute_wire_diff(self._last_emitted_wire, new_nodes)

        if self.rev == 0:
            prev_rev = self.rev
            self.rev += 1
            self._commit_emission(ts, eff_app, eff_win, new_focused_id)
            return SceneDelta(
                rev=self.rev,
                prev_rev=prev_rev,
                transition="initial",
                app_name=eff_app,
                window_title=eff_win,
                focused_id=new_focused_id,
                added=added,
                updated=updated,
                removed=removed,
                canvas_dirty_rect=canvas_dirty_rect,
            )

        # Window title is wire metadata even when the node set is unchanged.
        window_changed = eff_win != self._last_emitted_window

        # Scroll/animation storm debouncing
        if (
            not app_switched
            and not window_changed
            and self._is_scroll_only_update(added, updated, removed)
            and (ts - self._last_emit_time) < scroll_debounce_s
        ):
            self._pending_scroll = True
            return SceneDelta(
                rev=self.rev,
                prev_rev=self.rev,
                transition="none",
                app_name=eff_app,
                window_title=eff_win,
                focused_id=new_focused_id,
            )

        had_modal = any(bool(w.get("dialog")) for w in self._last_emitted_wire.values())
        has_modal = any(bool(n.dialog_context) for n in new_nodes.values())

        if app_switched:
            transition = "app_switched"
        elif not had_modal and has_modal:
            transition = "modal_opened"
        elif had_modal and not has_modal:
            transition = "modal_closed"
        elif window_changed or added or removed:
            transition = "elements_mutated"
        elif updated:
            if self._is_scroll_only_update(added, updated, removed):
                transition = "scroll_settled"
            elif any("value" in p for p in updated):
                transition = "value_changed"
            elif any("focused" in p for p in updated) or (new_focused_id != self._last_emitted_focused):
                transition = "focus_changed"
            else:
                transition = "elements_mutated"
        elif new_focused_id != self._last_emitted_focused:
            transition = "focus_changed"
        elif canvas_dirty_rect is not None:
            transition = "canvas_updated"
        else:
            transition = "none"

        if transition == "none":
            return SceneDelta(
                rev=self.rev,
                prev_rev=self.rev,
                transition="none",
                app_name=eff_app,
                window_title=eff_win,
                focused_id=new_focused_id,
            )

        prev_rev = self.rev
        self.rev += 1
        self._commit_emission(ts, eff_app, eff_win, new_focused_id)
        return SceneDelta(
            rev=self.rev,
            prev_rev=prev_rev,
            transition=transition,
            app_name=eff_app,
            window_title=eff_win,
            focused_id=new_focused_id,
            added=added,
            updated=updated,
            removed=removed,
            canvas_dirty_rect=canvas_dirty_rect,
        )

    def flush_pending_scroll(self, now: float | None = None) -> SceneDelta:
        """Emit a 'scroll_settled' delta if scroll updates were previously debounced."""
        ts = time.monotonic() if now is None else float(now)
        if not self._pending_scroll:
            return SceneDelta(
                rev=self.rev,
                prev_rev=self.rev,
                transition="none",
                app_name=self.app_name,
                window_title=self.window_title,
                focused_id=self.focused_id,
            )

        added, updated, removed = self._compute_wire_diff(self._last_emitted_wire, self.nodes)
        if not added and not updated and not removed:
            self._pending_scroll = False
            return SceneDelta(
                rev=self.rev,
                prev_rev=self.rev,
                transition="none",
                app_name=self.app_name,
                window_title=self.window_title,
                focused_id=self.focused_id,
            )

        prev_rev = self.rev
        self.rev += 1
        self._commit_emission(ts, self.app_name, self.window_title, self.focused_id)
        return SceneDelta(
            rev=self.rev,
            prev_rev=prev_rev,
            transition="scroll_settled",
            app_name=self.app_name,
            window_title=self.window_title,
            focused_id=self.focused_id,
            added=added,
            updated=updated,
            removed=removed,
        )

    def merge_visual_nodes(
        self,
        visual_nodes: Sequence[SceneNode],
        now: float | None = None,
        dhash: int = 0,
    ) -> SceneDelta:
        """Insert or update visually grounded nodes (`source='visual'`) into the SceneGraph."""
        ts = time.monotonic() if now is None else float(now)
        if not visual_nodes:
            return SceneDelta(
                rev=self.rev,
                prev_rev=self.rev,
                transition="none",
                app_name=self.app_name,
                window_title=self.window_title,
                focused_id=self.focused_id,
            )

        if dhash:
            self._last_visual_dhash = int(dhash)

        for vnode in visual_nodes:
            vnode.source = "visual"
            self.nodes[vnode.id] = vnode

        added, updated, removed = self._compute_wire_diff(self._last_emitted_wire, self.nodes)
        if not added and not updated and not removed:
            return SceneDelta(
                rev=self.rev,
                prev_rev=self.rev,
                transition="none",
                app_name=self.app_name,
                window_title=self.window_title,
                focused_id=self.focused_id,
            )

        prev_rev = self.rev
        self.rev += 1
        self._commit_emission(ts, self.app_name, self.window_title, self.focused_id)
        return SceneDelta(
            rev=self.rev,
            prev_rev=prev_rev,
            transition="elements_mutated",
            app_name=self.app_name,
            window_title=self.window_title,
            focused_id=self.focused_id,
            added=added,
            updated=updated,
            removed=removed,
        )

    def snapshot(
        self,
        frame: Frame | None = None,
        dhash: int = 0,
        timestamp: float | None = None,
    ) -> Observation:
        """Create a synchronized Observation combining current SceneGraph state and optional Frame."""
        ts = (
            float(timestamp)
            if timestamp is not None
            else (frame.timestamp if frame is not None else time.time())
        )
        eff_dhash = dhash if dhash else (frame.dhash if frame is not None else 0)
        sw, sh = self.screen_size
        if (sw <= 0 or sh <= 0) and frame is not None:
            sw, sh = frame.width, frame.height
        return Observation(
            scene_revision=self.rev,
            dhash=eff_dhash,
            timestamp=ts,
            app_name=self.app_name,
            window_title=self.window_title,
            screen_width=sw,
            screen_height=sh,
            focused_id=self.focused_id,
            nodes=[node.to_wire_dict() for node in self.nodes.values()],
            frame=frame,
            page_url=self.page_url,
        )

    def _find_target_id(self, command: Command, nodes: dict[str, SceneNode]) -> str | None:
        if command.target_id:
            return command.target_id[1:] if command.target_id.startswith("#") else command.target_id
        if command.target_query:
            q = clean_ui_text(command.target_query).lower()
            for nid, node in nodes.items():
                if clean_ui_text(node.label).lower() == q:
                    return nid
            for nid, node in nodes.items():
                if q and q in clean_ui_text(node.label).lower():
                    return nid
        return None

    def verify_effect_locally(
        self,
        prev_nodes: dict[str, SceneNode],
        prev_focused: str | None,
        command: Command,
    ) -> VerifyVerdict | None:
        """Zero-token post-action verification using SceneGraph state differences."""
        verb = command.verb
        tid = self._find_target_id(command, self.nodes) or self._find_target_id(command, prev_nodes)

        if verb == "fill":
            cur_node = self.nodes.get(tid) if tid else (self.nodes.get(self.focused_id) if self.focused_id else None)
            prev_node = prev_nodes.get(cur_node.id) if cur_node else (prev_nodes.get(tid) if tid else None)
            if cur_node is not None and command.text is not None:
                expected = clean_ui_text(command.text, max_len=MAX_VALUE_LEN)
                if cur_node.value == expected or (expected and expected in cur_node.value):
                    return VerifyVerdict(
                        status="confirmed",
                        reason=f"Node {cur_node.id} value updated to {cur_node.value!r}",
                        confidence=0.95,
                        via="json_delta",
                    )
                if prev_node is not None and cur_node.value != prev_node.value:
                    return VerifyVerdict(
                        status="confirmed",
                        reason=f"Node {cur_node.id} value changed from {prev_node.value!r} to {cur_node.value!r}",
                        confidence=0.85,
                        via="json_delta",
                    )
                if prev_node is not None and cur_node.value == prev_node.value and cur_node.value != expected:
                    return VerifyVerdict(
                        status="contradicted",
                        reason=f"Node {cur_node.id} value remained {cur_node.value!r}, expected {expected!r}",
                        confidence=0.85,
                        via="json_delta",
                    )
            return None

        if verb == "type":
            target_id = self.focused_id or prev_focused
            if target_id and target_id in self.nodes:
                cur_node = self.nodes[target_id]
                prev_node = prev_nodes.get(target_id)
                expected = clean_ui_text(command.text or "", max_len=MAX_VALUE_LEN)
                if expected and expected in cur_node.value:
                    return VerifyVerdict(
                        status="confirmed",
                        reason=f"Focused node {cur_node.id} contains typed text",
                        confidence=0.92,
                        via="json_delta",
                    )
                if prev_node is not None and cur_node.value != prev_node.value:
                    return VerifyVerdict(
                        status="confirmed",
                        reason=f"Focused node {cur_node.id} value changed",
                        confidence=0.85,
                        via="json_delta",
                    )
            return None

        if verb == "focus":
            cur_node = self.nodes.get(tid) if tid else None
            if cur_node is not None and (cur_node.focused or self.focused_id == cur_node.id):
                return VerifyVerdict(
                    status="confirmed",
                    reason=f"Focus moved to {cur_node.id}",
                    confidence=0.95,
                    via="json_delta",
                )
            if cur_node is not None and self.focused_id == prev_focused:
                return VerifyVerdict(
                    status="contradicted",
                    reason=f"Target {cur_node.id} did not acquire focus",
                    confidence=0.85,
                    via="json_delta",
                )
            return None

        if verb in {"click", "double"}:
            prev_ax_nodes = {nid: n for nid, n in prev_nodes.items() if n.source != "visual"}
            cur_ax_nodes = {nid: n for nid, n in self.nodes.items() if n.source != "visual"}
            had_modal = any(bool(n.dialog_context) for n in prev_ax_nodes.values())
            has_modal = any(bool(n.dialog_context) for n in cur_ax_nodes.values())
            if had_modal and not has_modal:
                return VerifyVerdict(
                    status="confirmed",
                    reason="Modal dialog closed after click",
                    confidence=0.92,
                    via="json_delta",
                )
            if not had_modal and has_modal:
                return VerifyVerdict(
                    status="confirmed",
                    reason="Modal dialog opened after click",
                    confidence=0.92,
                    via="json_delta",
                )

            if tid is not None:
                prev_n = prev_nodes.get(tid)
                cur_n = self.nodes.get(tid)
                # Ephemeral visual-grounder nodes (v_*) are never emitted by AX trees; their purge
                # must NOT be mistaken for a real UI dismissal when AX state is unchanged.
                if prev_n is not None and prev_n.source != "visual":
                    if cur_n is None:
                        return VerifyVerdict(
                            status="confirmed",
                            reason=f"Target {tid} dismissed/replaced after click",
                            confidence=0.88,
                            via="json_delta",
                        )
                    if (
                        cur_n.value != prev_n.value
                        or cur_n.label != prev_n.label
                        or cur_n.enabled != prev_n.enabled
                    ):
                        return VerifyVerdict(
                            status="confirmed",
                            reason=f"Target {tid} state mutated after click",
                            confidence=0.90,
                            via="json_delta",
                        )

            if set(prev_ax_nodes.keys()) != set(cur_ax_nodes.keys()):
                return VerifyVerdict(
                    status="confirmed",
                    reason="Visible UI elements mutated after click",
                    confidence=0.85,
                    via="json_delta",
                )
            if self.focused_id != prev_focused:
                return VerifyVerdict(
                    status="confirmed",
                    reason=f"Focus changed to {self.focused_id}",
                    confidence=0.80,
                    via="json_delta",
                )
            return None

        if verb == "scroll":
            prev_ax_nodes = {nid: n for nid, n in prev_nodes.items() if n.source != "visual"}
            cur_ax_nodes = {nid: n for nid, n in self.nodes.items() if n.source != "visual"}
            if set(prev_ax_nodes.keys()) != set(cur_ax_nodes.keys()):
                return VerifyVerdict(
                    status="confirmed",
                    reason="Visible elements changed after scroll",
                    confidence=0.85,
                    via="json_delta",
                )
            for nid, cur_n in cur_ax_nodes.items():
                prev_n = prev_ax_nodes.get(nid)
                if prev_n is not None and prev_n.norm_box != cur_n.norm_box:
                    return VerifyVerdict(
                        status="confirmed",
                        reason="Element positions shifted after scroll",
                        confidence=0.85,
                        via="json_delta",
                    )
            return None

        return None
