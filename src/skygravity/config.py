"""SkyGravity configuration management: TOML parsing, environment overrides, platform paths, and secure API key loading/redaction."""

from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Mapping

from skygravity.core.contracts import ActionMode

DEFAULT_EXCLUDE_APPS: tuple[str, ...] = (
    "1Password",
    "Bitwarden",
    "KeePassXC",
    "Keychain Access",
    "Windows Security",
)


@dataclass
class ModelRoutingConfig:
    live_model: str = "gemini-4-live"
    decider_model: str = "gemini-decision-2"
    grounder_model: str = "gemini-3.5-flash-lite"
    fallback_planner_model: str = "gemini-4-hydrogen"


@dataclass
class SkyGravityConfig:
    default_mode: str = "background"
    max_fps: float = 1.0
    scroll_debounce_s: float = 0.10
    clause_pause_s: float = 0.32
    confirm_threshold: float = 0.65
    require_confirmations: bool = True
    background_keyboard_fallback: bool = True
    exclude_apps: tuple[str, ...] = DEFAULT_EXCLUDE_APPS
    models: ModelRoutingConfig = field(default_factory=ModelRoutingConfig)
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"

    def gemini_api_key(self, env: Mapping[str, str] | None = None) -> str | None:
        """Reads GEMINI_API_KEY or GOOGLE_API_KEY from environment or secure config file at runtime."""
        environ = env if env is not None else os.environ

        # 1. Check direct environment variables
        for key in ("SKYGRAVITY_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
            val = environ.get(key)
            if val and val.strip():
                return val.strip()

        # 2. Check platform-specific config/env file (~/.config/skygravity/env or %APPDATA%\\SkyGravity\\env)
        try:
            if sys.platform == "win32":
                appdata = environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
                env_file = Path(appdata) / "SkyGravity" / "env"
            else:
                config_dir = environ.get("XDG_CONFIG_HOME")
                if config_dir:
                    env_file = Path(config_dir) / "skygravity" / "env"
                else:
                    env_file = Path.home() / ".config" / "skygravity" / "env"

            if env_file.is_file():
                # On POSIX, check 0600 file permissions if possible
                if sys.platform != "win32":
                    try:
                        st_mode = env_file.stat().st_mode
                        if st_mode & 0o077 != 0:
                            pass
                    except Exception:
                        pass

                content = env_file.read_text(encoding="utf-8")
                for line in content.splitlines():
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if "=" in line:
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip("'\"")
                        if k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "SKYGRAVITY_GEMINI_API_KEY") and v:
                            return v
        except Exception:
            pass

        return None

    def to_public_dict(self, env: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Returns full config dict with has_gemini_api_key boolean and NO raw secrets."""
        d = asdict(self)
        d["exclude_apps"] = list(d.get("exclude_apps", DEFAULT_EXCLUDE_APPS))
        api_key = self.gemini_api_key(env)
        d["has_gemini_api_key"] = bool(api_key)
        d.pop("gemini_api_key", None)
        return d

    def __repr__(self) -> str:
        d = self.to_public_dict()
        return f"SkyGravityConfig({d!r})"


def default_config_path(platform: str | None = None) -> Path:
    plat = platform if platform is not None else sys.platform
    if plat == "win32":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / "SkyGravity" / "config.toml"
    else:
        config_dir = os.environ.get("XDG_CONFIG_HOME")
        if config_dir:
            return Path(config_dir) / "skygravity" / "config.toml"
        return Path.home() / ".config" / "skygravity" / "config.toml"


def load_config(path: str | Path | None = None, env: Mapping[str, str] | None = None) -> SkyGravityConfig:
    environ = env if env is not None else os.environ
    cfg = SkyGravityConfig()

    conf_path = Path(path) if path is not None else default_config_path()
    if conf_path.is_file():
        try:
            with open(conf_path, "rb") as f:
                data = tomllib.load(f)
            if "default_mode" in data:
                mode = str(data["default_mode"])
                if mode in ActionMode.ALL:
                    cfg.default_mode = mode
            if "max_fps" in data:
                cfg.max_fps = float(data["max_fps"])
            if "scroll_debounce_s" in data:
                cfg.scroll_debounce_s = float(data["scroll_debounce_s"])
            if "clause_pause_s" in data:
                cfg.clause_pause_s = float(data["clause_pause_s"])
            if "confirm_threshold" in data:
                cfg.confirm_threshold = float(data["confirm_threshold"])
            if "require_confirmations" in data:
                cfg.require_confirmations = bool(data["require_confirmations"])
            if "background_keyboard_fallback" in data:
                cfg.background_keyboard_fallback = bool(data["background_keyboard_fallback"])
            if "exclude_apps" in data:
                cfg.exclude_apps = tuple(str(x) for x in data["exclude_apps"])
            if "gemini_base_url" in data:
                cfg.gemini_base_url = str(data["gemini_base_url"])

            if "models" in data and isinstance(data["models"], dict):
                m = data["models"]
                cfg.models = ModelRoutingConfig(
                    live_model=str(m.get("live_model", cfg.models.live_model)),
                    decider_model=str(m.get("decider_model", cfg.models.decider_model)),
                    grounder_model=str(m.get("grounder_model", cfg.models.grounder_model)),
                    fallback_planner_model=str(m.get("fallback_planner_model", cfg.models.fallback_planner_model)),
                )
        except Exception:
            pass

    # Environment overrides
    env_mode = environ.get("SKYGRAVITY_MODE")
    if env_mode and env_mode in ActionMode.ALL:
        cfg.default_mode = env_mode

    env_live = environ.get("SKYGRAVITY_LIVE_MODEL")
    if env_live:
        cfg.models.live_model = env_live

    env_decider = environ.get("SKYGRAVITY_DECIDER_MODEL")
    if env_decider:
        cfg.models.decider_model = env_decider

    env_grounder = environ.get("SKYGRAVITY_GROUNDER_MODEL")
    if env_grounder:
        cfg.models.grounder_model = env_grounder

    env_bg_kbd = environ.get("SKYGRAVITY_BG_KEYBOARD_FALLBACK")
    if env_bg_kbd is not None and env_bg_kbd.strip():
        cfg.background_keyboard_fallback = env_bg_kbd.strip().lower() not in {"0", "false", "no", "off"}

    env_exclude = environ.get("SKYGRAVITY_EXCLUDE_APPS")
    if env_exclude:
        apps = [a.strip() for a in env_exclude.split(",") if a.strip()]
        if apps:
            cfg.exclude_apps = tuple(apps)

    if cfg.default_mode not in ActionMode.ALL:
        cfg.default_mode = "background"

    return cfg
