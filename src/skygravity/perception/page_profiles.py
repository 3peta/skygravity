"""Privacy-safe, persistent, self-healing per-page UI profile cache."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from skygravity.core.contracts import SceneNode, clean_ui_text

_BROWSER_TITLE_SUFFIXES: tuple[str, ...] = (
    " - google chrome",
    " - chromium",
    " - microsoft edge",
    " - brave",
    " - vivaldi",
    " - arc",
    " - opera",
)

_NUMERIC_SEG_RE = re.compile(r"^\d+$")
_UUID_SEG_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f-]{27,}$", re.IGNORECASE)
_LONG_ID_SEG_RE = re.compile(r"^[A-Za-z0-9_-]{16,}$")
_DIGIT_RUN_RE = re.compile(r"\d{4,}")
_DISABLED_ENV_VALUES = frozenset({"0", "false", "no", "off"})


def sanitize_page_url(page_url: str) -> str:
    """Return scheme://host[:port]/path with userinfo, query string, and fragment stripped."""
    raw = (page_url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlparse(raw)
    except Exception:
        return ""
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    host = parsed.hostname.lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    path = parsed.path or "/"
    return urllib.parse.urlunparse((scheme, netloc, path, "", "", ""))


def _normalize_path_segment(seg: str) -> str:
    if not seg:
        return seg
    if _NUMERIC_SEG_RE.fullmatch(seg):
        return "*"
    if _UUID_SEG_RE.fullmatch(seg):
        return "*"
    if _LONG_ID_SEG_RE.fullmatch(seg) and any(ch.isdigit() for ch in seg):
        return "*"
    return seg


def _strip_browser_suffix(title: str) -> str:
    cleaned = clean_ui_text(title or "")
    low = cleaned.lower()
    for suffix in _BROWSER_TITLE_SUFFIXES:
        if low.endswith(suffix):
            return cleaned[: len(cleaned) - len(suffix)].strip()
    return cleaned


def normalize_page_key(
    page_url: str = "",
    app_name: str = "",
    window_title: str = "",
) -> str:
    """Build a privacy-safe canonical page key (`web:...` or `app:...|...`) with zero query params/tokens."""
    raw_url = (page_url or "").strip()
    if raw_url:
        try:
            parsed = urllib.parse.urlparse(raw_url)
        except Exception:
            parsed = None
        if parsed is not None and (parsed.scheme or "").lower() in {"http", "https"} and parsed.hostname:
            host = parsed.hostname.lower()
            try:
                port = parsed.port
            except ValueError:
                port = None
            host_part = f"[{host}]" if ":" in host else host
            if port is not None:
                host_part = f"{host_part}:{port}"
            raw_segs = [s for s in (parsed.path or "").split("/") if s]
            norm_segs = [_normalize_path_segment(s) for s in raw_segs]
            if norm_segs:
                return f"web:{host_part}/" + "/".join(norm_segs)
            return f"web:{host_part}"

    app_clean = clean_ui_text(app_name or "").lower()
    title_stripped = _strip_browser_suffix(window_title or "")
    title_clean = _DIGIT_RUN_RE.sub("*", title_stripped).lower()
    title_clean = " ".join(title_clean.split())
    if not app_clean and not title_clean:
        return ""
    return f"app:{app_clean}|{title_clean}"


def default_page_cache_path(
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    environ = os.environ if env is None else env
    override = str(environ.get("SKYGRAVITY_PAGE_CACHE_PATH") or "").strip()
    if override:
        return Path(override).expanduser()
    plat = platform if platform is not None else sys.platform
    if plat == "win32":
        local_app = environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local_app) / "SkyGravity" / "page_profiles.json"
    return Path.home() / ".cache" / "skygravity" / "page_profiles.json"


@dataclass(slots=True)
class PageAnchor:
    """Cached semantic UI anchor for zero-token resolution across visits."""

    query: str
    role: str = ""
    raw_role: str = ""
    automation_id: str = ""
    label: str = ""
    hit_count: int = 1
    miss_count: int = 0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "role": self.role,
            "raw_role": self.raw_role,
            "automation_id": self.automation_id,
            "label": self.label,
            "hit_count": self.hit_count,
            "miss_count": self.miss_count,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PageAnchor | None:
        query = clean_ui_text(str(data.get("query") or "")).lower()
        if not query:
            return None
        return cls(
            query=query,
            role=str(data.get("role") or ""),
            raw_role=str(data.get("raw_role") or ""),
            automation_id=clean_ui_text(str(data.get("automation_id") or "")),
            label=clean_ui_text(str(data.get("label") or "")),
            hit_count=max(0, int(data.get("hit_count", 1) or 0)),
            miss_count=max(0, int(data.get("miss_count", 0) or 0)),
            updated_at=float(data.get("updated_at", 0.0) or 0.0),
        )


@dataclass(slots=True)
class PageProfile:
    """Learned per-page execution preferences, DOM scope, safety rules, and semantic anchors."""

    page_key: str
    preferred_mode: str = ""
    settle_ms: int = 0
    canvas_heavy: bool = False
    uia_truncated_count: int = 0
    cdp_root_selector: str = ""
    exclude_selectors: list[str] = field(default_factory=list)
    confirm_labels: list[str] = field(default_factory=list)
    safe_labels: list[str] = field(default_factory=list)
    anchors: dict[str, PageAnchor] = field(default_factory=dict)
    bg_success_count: int = 0
    bg_fail_count: int = 0
    visit_count: int = 0
    updated_at: float = 0.0

    def record_settle_ms(self, observed_ms: int) -> None:
        val = max(0, int(observed_ms))
        if self.settle_ms <= 0:
            self.settle_ms = val
        else:
            self.settle_ms = int(round(0.3 * val + 0.7 * self.settle_ms))

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "page_key": self.page_key,
            "preferred_mode": self.preferred_mode,
            "settle_ms": self.settle_ms,
            "canvas_heavy": self.canvas_heavy,
            "uia_truncated_count": self.uia_truncated_count,
            "cdp_root_selector": self.cdp_root_selector,
            "exclude_selectors": list(self.exclude_selectors),
            "confirm_labels": list(self.confirm_labels),
            "safe_labels": list(self.safe_labels),
            "anchor_count": len(self.anchors),
            "bg_success_count": self.bg_success_count,
            "bg_fail_count": self.bg_fail_count,
            "visit_count": self.visit_count,
            "updated_at": self.updated_at,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_key": self.page_key,
            "preferred_mode": self.preferred_mode,
            "settle_ms": self.settle_ms,
            "canvas_heavy": self.canvas_heavy,
            "uia_truncated_count": self.uia_truncated_count,
            "cdp_root_selector": self.cdp_root_selector,
            "exclude_selectors": list(self.exclude_selectors),
            "confirm_labels": list(self.confirm_labels),
            "safe_labels": list(self.safe_labels),
            "anchors": {k: v.to_dict() for k, v in self.anchors.items()},
            "bg_success_count": self.bg_success_count,
            "bg_fail_count": self.bg_fail_count,
            "visit_count": self.visit_count,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PageProfile | None:
        page_key = str(data.get("page_key") or "").strip()
        if not page_key:
            return None
        raw_anchors = data.get("anchors") or {}
        anchors: dict[str, PageAnchor] = {}
        if isinstance(raw_anchors, Mapping):
            for k, v in raw_anchors.items():
                if isinstance(v, Mapping):
                    anc = PageAnchor.from_dict(v)
                    if anc is not None:
                        anchors[clean_ui_text(str(k)).lower() or anc.query] = anc
        return cls(
            page_key=page_key,
            preferred_mode=str(data.get("preferred_mode") or ""),
            settle_ms=max(0, int(data.get("settle_ms", 0) or 0)),
            canvas_heavy=bool(data.get("canvas_heavy", False)),
            uia_truncated_count=max(0, int(data.get("uia_truncated_count", 0) or 0)),
            cdp_root_selector=str(data.get("cdp_root_selector") or ""),
            exclude_selectors=[str(x) for x in (data.get("exclude_selectors") or []) if str(x).strip()],
            confirm_labels=[str(x) for x in (data.get("confirm_labels") or []) if str(x).strip()],
            safe_labels=[str(x) for x in (data.get("safe_labels") or []) if str(x).strip()],
            anchors=anchors,
            bg_success_count=max(0, int(data.get("bg_success_count", 0) or 0)),
            bg_fail_count=max(0, int(data.get("bg_fail_count", 0) or 0)),
            visit_count=max(0, int(data.get("visit_count", 0) or 0)),
            updated_at=float(data.get("updated_at", 0.0) or 0.0),
        )


class PageProfileStore:
    """Bounded, atomic JSON store for learned per-page UI profiles and semantic anchors."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        enabled: bool | None = None,
        persist: bool = True,
        max_profiles: int = 256,
        max_anchors_per_page: int = 64,
        env: Mapping[str, str] | None = None,
    ) -> None:
        environ = os.environ if env is None else env
        if enabled is None:
            raw_env = str(environ.get("SKYGRAVITY_PAGE_CACHE") or "").strip().lower()
            self.enabled = raw_env not in _DISABLED_ENV_VALUES
        else:
            self.enabled = bool(enabled)

        self.path: Path = (
            Path(path).expanduser() if path is not None else default_page_cache_path(env=environ)
        )
        self.persist: bool = bool(persist) and self.enabled
        self.max_profiles: int = max(1, int(max_profiles))
        self.max_anchors_per_page: int = max(1, int(max_anchors_per_page))
        self._profiles: dict[str, PageProfile] = {}

        if self.enabled and self.persist:
            self.load()

    def load(self) -> None:
        if not self.enabled or not self.persist:
            return
        try:
            if not self.path.is_file():
                return
            raw_text = self.path.read_text(encoding="utf-8")
            if not raw_text.strip():
                return
            data = json.loads(raw_text)
            if not isinstance(data, Mapping):
                return
            raw_profiles = data.get("profiles") if "profiles" in data else data
            if not isinstance(raw_profiles, Mapping):
                return
            loaded: dict[str, PageProfile] = {}
            for key, item in raw_profiles.items():
                if not isinstance(item, Mapping):
                    continue
                item_copy = dict(item)
                item_copy.setdefault("page_key", key)
                prof = PageProfile.from_dict(item_copy)
                if prof is not None:
                    loaded[prof.page_key] = prof
            self._profiles = loaded
            self._evict_profiles_if_needed()
        except Exception:
            # Never break runtime on corrupt or unreadable cache files
            return

    def save(self) -> None:
        if not self.enabled or not self.persist:
            return
        self._evict_profiles_if_needed()
        payload = {
            "version": 1,
            "profiles": {k: v.to_dict() for k, v in self._profiles.items()},
        }
        tmp_path: Path | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self.path.parent),
                prefix=".page_profiles_",
                suffix=".tmp",
                delete=False,
            ) as tf:
                tmp_path = Path(tf.name)
                json.dump(payload, tf, ensure_ascii=False, indent=2)
                tf.flush()
            os.replace(str(tmp_path), str(self.path))
        except Exception:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass

    def _evict_profiles_if_needed(self) -> None:
        while len(self._profiles) > self.max_profiles:
            oldest_key = min(
                self._profiles,
                key=lambda k: (self._profiles[k].updated_at, self._profiles[k].visit_count),
            )
            self._profiles.pop(oldest_key, None)

    def _evict_anchors_if_needed(self, profile: PageProfile) -> None:
        while len(profile.anchors) > self.max_anchors_per_page:
            victim_key = min(
                profile.anchors,
                key=lambda k: (profile.anchors[k].hit_count, profile.anchors[k].updated_at),
            )
            profile.anchors.pop(victim_key, None)

    def get(self, page_key: str) -> PageProfile | None:
        if not self.enabled or not page_key:
            return None
        return self._profiles.get(page_key)

    def get_or_create(self, page_key: str) -> PageProfile:
        if not page_key:
            raise ValueError("page_key must be non-empty")
        existing = self._profiles.get(page_key)
        if existing is not None:
            return existing
        prof = PageProfile(page_key=page_key, updated_at=time.time())
        if self.enabled:
            self._profiles[page_key] = prof
            self._evict_profiles_if_needed()
        return prof

    def lookup_anchor(
        self,
        page_key: str,
        query: str,
        scene_nodes: Mapping[str, SceneNode],
    ) -> SceneNode | None:
        if not self.enabled or not page_key or not query:
            return None
        norm_q = clean_ui_text(query).lower()
        if not norm_q:
            return None
        profile = self._profiles.get(page_key)
        if profile is None:
            return None
        anchor = profile.anchors.get(norm_q)
        if anchor is None:
            return None

        live_ax = [n for n in scene_nodes.values() if n.source == "ax"]
        matched: SceneNode | None = None

        # 1. Exact automation_id + matching role
        if anchor.automation_id:
            aid_matches = [
                n
                for n in live_ax
                if n.automation_id == anchor.automation_id
                and (not anchor.role or n.role == anchor.role)
            ]
            if len(aid_matches) == 1:
                matched = aid_matches[0]
            elif len(aid_matches) > 1 and anchor.label:
                anc_lbl = clean_ui_text(anchor.label).lower()
                lbl_refined = [n for n in aid_matches if clean_ui_text(n.label).lower() == anc_lbl]
                if len(lbl_refined) == 1:
                    matched = lbl_refined[0]

        # 2. Exact normalized label + matching role
        if matched is None and anchor.label:
            anc_lbl = clean_ui_text(anchor.label).lower()
            if anc_lbl:
                lbl_matches = [
                    n
                    for n in live_ax
                    if clean_ui_text(n.label).lower() == anc_lbl
                    and (not anchor.role or n.role == anchor.role)
                ]
                if len(lbl_matches) == 1:
                    matched = lbl_matches[0]

        now = time.time()
        if matched is not None:
            anchor.hit_count += 1
            anchor.miss_count = 0
            anchor.updated_at = now
            profile.updated_at = now
            self.save()
            return matched

        # Self-healing: track misses and evict stale anchor after >= 2 misses
        anchor.miss_count += 1
        anchor.updated_at = now
        profile.updated_at = now
        if anchor.miss_count >= 2:
            profile.anchors.pop(norm_q, None)
        self.save()
        return None

    def record_anchor(self, page_key: str, query: str, node: SceneNode) -> None:
        if not self.enabled or not page_key or not query or node is None:
            return
        if node.source != "ax":
            return
        norm_q = clean_ui_text(query).lower()
        clean_lbl = clean_ui_text(node.label)
        clean_aid = clean_ui_text(node.automation_id)
        if not norm_q or (not clean_aid and not clean_lbl):
            return
        # Ephemeral CDP sky_<seq>_<tag> refs are not stable across reloads when a label exists
        if clean_aid.startswith("sky_") and clean_lbl:
            clean_aid = ""

        now = time.time()
        profile = self.get_or_create(page_key)
        existing = profile.anchors.get(norm_q)
        if existing is not None:
            existing.role = node.role
            existing.raw_role = node.raw_role
            existing.automation_id = clean_aid
            existing.label = clean_lbl
            existing.miss_count = 0
            existing.hit_count += 1
            existing.updated_at = now
        else:
            profile.anchors[norm_q] = PageAnchor(
                query=norm_q,
                role=node.role,
                raw_role=node.raw_role,
                automation_id=clean_aid,
                label=clean_lbl,
                hit_count=1,
                miss_count=0,
                updated_at=now,
            )
        profile.updated_at = now
        self._evict_anchors_if_needed(profile)
        self.save()

    def record_act_outcome(
        self,
        page_key: str,
        *,
        tier_used: str,
        ok: bool,
        detail: str = "",
    ) -> None:
        _ = detail
        if not self.enabled or not page_key or not tier_used:
            return
        now = time.time()
        profile = self.get_or_create(page_key)
        if tier_used == "tier1_ax_bg":
            if ok:
                profile.bg_success_count += 1
                profile.preferred_mode = "background"
            else:
                profile.bg_fail_count += 1
                if profile.bg_success_count == 0 and profile.bg_fail_count >= 2:
                    profile.preferred_mode = "drive"
        profile.updated_at = now
        self.save()

    def record_observe(
        self,
        page_key: str,
        *,
        uia_truncated: bool = False,
        canvas_only: bool = False,
    ) -> None:
        if not self.enabled or not page_key:
            return
        now = time.time()
        profile = self.get_or_create(page_key)
        profile.visit_count += 1
        if uia_truncated:
            profile.uia_truncated_count += 1
        if canvas_only:
            profile.canvas_heavy = True
        profile.updated_at = now
        self.save()

    def list_profiles(self) -> list[dict[str, Any]]:
        if not self.enabled:
            return []
        ordered = sorted(
            self._profiles.values(),
            key=lambda p: p.updated_at,
            reverse=True,
        )
        return [p.to_summary_dict() for p in ordered]

    def delete(self, page_key: str) -> bool:
        if not self.enabled or not page_key:
            return False
        removed = self._profiles.pop(page_key, None) is not None
        if removed:
            self.save()
        return removed

    def clear(self) -> int:
        if not self.enabled:
            return 0
        count = len(self._profiles)
        self._profiles.clear()
        self.save()
        return count
