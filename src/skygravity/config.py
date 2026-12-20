"""SkyGravity configuration management: TOML parsing, environment overrides, platform paths, and secure API key loading/redaction."""

from __future__ import annotations

import os
import sys
import tomllib
import urllib.parse
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from skygravity.core.contracts import ActionMode

DEFAULT_EXCLUDE_APPS: tuple[str, ...] = (
    "1Password",
    "Bitwarden",
    "KeePassXC",
    "Keychain Access",
    "Windows Security",
)

KNOWN_PROVIDERS: frozenset[str] = frozenset(
    {
        "gemini",
        "google",
        "openai",
        "openai_compat",
        "openrouter",
        "groq",
        "cerebras",
        "deepseek",
        "together",
        "ollama",
        "vllm",
        "lmstudio",
        "anthropic",
        "offline",
        "heuristic",
    }
)

_PROVIDER_ALIASES: dict[str, str] = {
    "google": "gemini",
    "heuristic": "offline",
}

_PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "gemini": {
        "protocol": "gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "keys": ("SKYGRAVITY_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"),
        "keyless_allowed": False,
    },
    "openai": {
        "protocol": "openai_compat",
        "base_url": "https://api.openai.com/v1",
        "keys": ("OPENAI_API_KEY",),
        "keyless_allowed": False,
    },
    "openai_compat": {
        "protocol": "openai_compat",
        "base_url": "http://127.0.0.1:8000/v1",
        "keys": ("OPENAI_API_KEY", "SKYGRAVITY_OPENAI_API_KEY"),
        "keyless_allowed": True,
    },
    "openrouter": {
        "protocol": "openai_compat",
        "base_url": "https://openrouter.ai/api/v1",
        "keys": ("OPENROUTER_API_KEY", "OPENAI_API_KEY"),
        "keyless_allowed": False,
    },
    "groq": {
        "protocol": "openai_compat",
        "base_url": "https://api.groq.com/openai/v1",
        "keys": ("GROQ_API_KEY", "OPENAI_API_KEY"),
        "keyless_allowed": False,
    },
    "cerebras": {
        "protocol": "openai_compat",
        "base_url": "https://api.cerebras.ai/v1",
        "keys": ("CEREBRAS_API_KEY", "OPENAI_API_KEY"),
        "keyless_allowed": False,
    },
    "deepseek": {
        "protocol": "openai_compat",
        "base_url": "https://api.deepseek.com/v1",
        "keys": ("DEEPSEEK_API_KEY", "OPENAI_API_KEY"),
        "keyless_allowed": False,
    },
    "together": {
        "protocol": "openai_compat",
        "base_url": "https://api.together.xyz/v1",
        "keys": ("TOGETHER_API_KEY", "OPENAI_API_KEY"),
        "keyless_allowed": False,
    },
    "ollama": {
        "protocol": "openai_compat",
        "base_url": "http://127.0.0.1:11434/v1",
        "keys": ("OLLAMA_API_KEY", "OPENAI_API_KEY"),
        "keyless_allowed": True,
    },
    "vllm": {
        "protocol": "openai_compat",
        "base_url": "http://127.0.0.1:8000/v1",
        "keys": ("VLLM_API_KEY", "OPENAI_API_KEY"),
        "keyless_allowed": True,
    },
    "lmstudio": {
        "protocol": "openai_compat",
        "base_url": "http://127.0.0.1:1234/v1",
        "keys": ("LMSTUDIO_API_KEY", "OPENAI_API_KEY"),
        "keyless_allowed": True,
    },
    "anthropic": {
        "protocol": "anthropic",
        "base_url": "https://api.anthropic.com/v1",
        "keys": ("ANTHROPIC_API_KEY",),
        "keyless_allowed": False,
    },
    "offline": {
        "protocol": "offline",
        "base_url": "",
        "keys": (),
        "keyless_allowed": True,
    },
}

_ROLES: tuple[str, ...] = ("live", "decider", "grounder", "leader", "worker", "planner")
_VALID_DEFAULT_TRACKS: frozenset[str] = frozenset(
    {"auto", "reflex_live", "solo_worker", "leader_workers", "external_agent"}
)
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


def normalize_provider(provider: str) -> str:
    p = (provider or "").strip().lower()
    return _PROVIDER_ALIASES.get(p, p)


def is_loopback_url(url: str) -> bool:
    if not url:
        return False
    parsed = urllib.parse.urlparse(url.strip())
    host = (parsed.hostname or "").strip().lower()
    return host in _LOOPBACK_HOSTS


def parse_model_spec(spec: str, configured_provider: str = "") -> tuple[str, str]:
    """Parse `provider:model` shorthand or infer provider from model name.

    Splits ONLY on the first colon when the prefix is a known provider so Ollama
    model tags such as `"ollama:qwen2.5:7b"` preserve `"qwen2.5:7b"`.
    """
    raw = (spec or "").strip()
    conf_p = normalize_provider(configured_provider)

    if not raw:
        if conf_p in _PROVIDER_PRESETS:
            return (conf_p, "heuristic" if conf_p == "offline" else "")
        return ("gemini", "")

    if ":" in raw:
        prefix, rest = raw.split(":", 1)
        p_cand = prefix.strip().lower()
        if p_cand in KNOWN_PROVIDERS:
            norm_p = normalize_provider(p_cand)
            model_name = rest.strip()
            if norm_p == "offline" and not model_name:
                model_name = "heuristic"
            return (norm_p, model_name)

    low = raw.lower()
    if low in {"offline", "heuristic"}:
        return ("offline", "heuristic")
    if low.startswith("gemini") or low.startswith("models/gemini"):
        return ("gemini", raw)
    if low.startswith("claude-"):
        return ("anthropic", raw)
    if low.startswith(("gpt-", "o1-", "o3-", "o4-")):
        return (conf_p if conf_p in _PROVIDER_PRESETS and conf_p != "gemini" else "openai", raw)

    if conf_p in _PROVIDER_PRESETS:
        return (conf_p, raw)
    return ("gemini", raw)


def _env_file_path(environ: Mapping[str, str]) -> Path:
    if sys.platform == "win32":
        appdata = environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / "SkyGravity" / "env"
    config_dir = environ.get("XDG_CONFIG_HOME")
    if config_dir:
        return Path(config_dir) / "skygravity" / "env"
    return Path.home() / ".config" / "skygravity" / "env"


def _read_env_file(environ: Mapping[str, str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    try:
        env_file = _env_file_path(environ)
        if not env_file.is_file():
            return parsed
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
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip("'\"")
            if k and v:
                parsed[k] = v
    except Exception:
        pass
    return parsed


def lookup_api_key(key_names: Sequence[str], env: Mapping[str, str] | None = None) -> str | None:
    """Look up the first non-empty API key in `env` or the secure SkyGravity env file."""
    environ = env if env is not None else os.environ
    clean_names = [k.strip() for k in key_names if k and k.strip()]
    if not clean_names:
        return None

    for key in clean_names:
        val = environ.get(key)
        if val and val.strip():
            return val.strip()

    file_vars = _read_env_file(environ)
    for key in clean_names:
        val = file_vars.get(key)
        if val and val.strip():
            return val.strip()

    return None


@dataclass
class ModelRoutingConfig:
    live_model: str = "gemini-4-live"
    decider_model: str = "gemini-decision-2"
    grounder_model: str = "gemini-3.5-flash-lite"
    leader_model: str = "gemini-4-neon"
    worker_model: str = "gemini-4-hydrogen"
    fallback_planner_model: str = "gemini-4-hydrogen"


@dataclass
class RoleEndpointConfig:
    provider: str = ""
    base_url: str = ""
    api_key_env: str = ""
    use_logprobs: bool = True
    extra_headers: dict[str, str] = field(default_factory=dict, repr=False)


@dataclass
class EndpointsConfig:
    live: RoleEndpointConfig = field(default_factory=RoleEndpointConfig)
    decider: RoleEndpointConfig = field(default_factory=RoleEndpointConfig)
    grounder: RoleEndpointConfig = field(default_factory=RoleEndpointConfig)
    leader: RoleEndpointConfig = field(default_factory=RoleEndpointConfig)
    worker: RoleEndpointConfig = field(default_factory=RoleEndpointConfig)
    planner: RoleEndpointConfig = field(default_factory=RoleEndpointConfig)


@dataclass(slots=True)
class ResolvedEndpoint:
    """Fully resolved non-secret endpoint metadata plus lazy secret `api_key()` lookup."""

    role: str
    provider: str
    protocol: str
    model: str
    base_url: str
    has_api_key: bool
    keyless_allowed: bool
    use_logprobs: bool
    extra_headers: dict[str, str] = field(default_factory=dict, repr=False)
    _key_names: tuple[str, ...] = field(default=(), repr=False)
    _env_snapshot: Mapping[str, str] | None = field(default=None, repr=False)

    def api_key(self, env: Mapping[str, str] | None = None) -> str:
        eff_env = env if env is not None else self._env_snapshot
        return lookup_api_key(self._key_names, env=eff_env) or ""

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "protocol": self.protocol,
            "model": self.model,
            "base_url": self.base_url,
            "ready": bool(self.has_api_key or self.keyless_allowed),
        }


@dataclass
class SkyGravityConfig:
    default_mode: str = "background"
    default_track: str = "auto"
    max_fps: float = 1.0
    scroll_debounce_s: float = 0.10
    clause_pause_s: float = 0.32
    confirm_threshold: float = 0.65
    require_confirmations: bool = True
    background_keyboard_fallback: bool = True
    exclude_apps: tuple[str, ...] = DEFAULT_EXCLUDE_APPS
    enable_page_cache: bool = True
    page_cache_path: str = ""
    pause_on_human_input: bool = True
    human_input_cooldown_s: float = 1.2
    cjk_clipboard_paste: bool = True
    models: ModelRoutingConfig = field(default_factory=ModelRoutingConfig)
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    endpoints: EndpointsConfig = field(default_factory=EndpointsConfig)

    def gemini_api_key(self, env: Mapping[str, str] | None = None) -> str | None:
        """Reads GEMINI_API_KEY or GOOGLE_API_KEY from environment or secure config file at runtime."""
        return lookup_api_key(
            ("SKYGRAVITY_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"),
            env=env,
        )

    @staticmethod
    def _is_empty_endpoint(ep: RoleEndpointConfig) -> bool:
        return not (ep.provider.strip() or ep.base_url.strip() or ep.api_key_env.strip() or ep.extra_headers)

    def resolve_role_endpoint(
        self,
        role: str,
        env: Mapping[str, str] | None = None,
    ) -> ResolvedEndpoint:
        role_norm = (role or "").strip().lower()
        if role_norm not in _ROLES:
            raise ValueError(f"Unknown role {role!r}; expected one of {_ROLES}")

        environ = env if env is not None else os.environ
        role_cfg: RoleEndpointConfig = getattr(self.endpoints, role_norm)
        if role_norm == "leader" and self._is_empty_endpoint(role_cfg) and not self._is_empty_endpoint(self.endpoints.planner):
            role_cfg = self.endpoints.planner
        elif role_norm == "planner" and self._is_empty_endpoint(role_cfg) and not self._is_empty_endpoint(self.endpoints.leader):
            role_cfg = self.endpoints.leader

        raw_model_map = {
            "live": self.models.live_model,
            "decider": self.models.decider_model,
            "grounder": self.models.grounder_model,
            "leader": self.models.leader_model,
            "worker": self.models.worker_model,
            "planner": self.models.fallback_planner_model,
        }
        raw_model = raw_model_map[role_norm]

        provider, model = parse_model_spec(raw_model, configured_provider=role_cfg.provider)
        preset = _PROVIDER_PRESETS.get(provider, _PROVIDER_PRESETS["openai_compat"])
        protocol = str(preset["protocol"])

        if role_cfg.base_url.strip():
            base_url = role_cfg.base_url.strip()
        elif provider == "gemini":
            base_url = self.gemini_base_url.strip() or str(preset["base_url"])
        elif provider == "openai_compat":
            base_url = environ.get("OPENAI_BASE_URL", "").strip() or str(preset["base_url"])
        else:
            base_url = str(preset["base_url"])
        base_url = base_url.rstrip("/")

        if provider in {"openai", "openai_compat"}:
            keyless_allowed = is_loopback_url(base_url)
        else:
            keyless_allowed = bool(preset["keyless_allowed"])

        key_names: list[str] = [f"SKYGRAVITY_{role_norm.upper()}_API_KEY"]
        if role_norm == "leader":
            key_names.append("SKYGRAVITY_PLANNER_API_KEY")
        elif role_norm == "planner":
            key_names.append("SKYGRAVITY_LEADER_API_KEY")
        if role_cfg.api_key_env.strip():
            key_names.append(role_cfg.api_key_env.strip())
        for k in preset["keys"]:
            if k not in key_names:
                key_names.append(k)
        key_tuple = tuple(key_names)

        found_key = lookup_api_key(key_tuple, env=env)
        return ResolvedEndpoint(
            role=role_norm,
            provider=provider,
            protocol=protocol,
            model=model,
            base_url=base_url,
            has_api_key=bool(found_key),
            keyless_allowed=keyless_allowed,
            use_logprobs=bool(role_cfg.use_logprobs),
            extra_headers=dict(role_cfg.extra_headers),
            _key_names=key_tuple,
            _env_snapshot=env,
        )

    def to_public_dict(self, env: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Returns full config dict with has_gemini_api_key boolean, resolved_endpoints, and NO raw secrets."""
        d = asdict(self)
        for endpoint in d["endpoints"].values():
            endpoint["extra_headers"] = dict.fromkeys(endpoint["extra_headers"], "[redacted]")
        d["exclude_apps"] = list(d.get("exclude_apps", DEFAULT_EXCLUDE_APPS))
        api_key = self.gemini_api_key(env)
        d["has_gemini_api_key"] = bool(api_key)
        d.pop("gemini_api_key", None)
        d["resolved_endpoints"] = {
            role: self.resolve_role_endpoint(role, env=env).to_public_dict()
            for role in _ROLES
        }
        return d

    def __repr__(self) -> str:
        d = self.to_public_dict()
        return f"SkyGravityConfig({d!r})"


def default_config_path(
    platform: str | None = None, *, env: Mapping[str, str] | None = None,
) -> Path:
    environ = env if env is not None else os.environ
    plat = platform if platform is not None else sys.platform
    if plat == "win32":
        appdata = environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / "SkyGravity" / "config.toml"
    else:
        config_dir = environ.get("XDG_CONFIG_HOME")
        if config_dir:
            return Path(config_dir) / "skygravity" / "config.toml"
        return Path.home() / ".config" / "skygravity" / "config.toml"


def _parse_role_endpoint(raw: Any) -> RoleEndpointConfig:
    if not isinstance(raw, dict):
        return RoleEndpointConfig()
    headers_raw = raw.get("extra_headers")
    headers = (
        {str(k): str(v) for k, v in headers_raw.items()}
        if isinstance(headers_raw, dict)
        else {}
    )
    return RoleEndpointConfig(
        provider=str(raw.get("provider", "") or "").strip(),
        base_url=str(raw.get("base_url", "") or "").strip(),
        api_key_env=str(raw.get("api_key_env", "") or "").strip(),
        use_logprobs=bool(raw.get("use_logprobs", True)),
        extra_headers=headers,
    )


def load_config(path: str | Path | None = None, env: Mapping[str, str] | None = None) -> SkyGravityConfig:
    environ = env if env is not None else os.environ
    cfg = SkyGravityConfig()

    conf_path = Path(path) if path is not None else default_config_path(env=environ)
    if conf_path.is_file():
        try:
            with open(conf_path, "rb") as f:
                data = tomllib.load(f)
            if "default_mode" in data:
                mode = str(data["default_mode"])
                if mode in ActionMode.ALL:
                    cfg.default_mode = mode
            if "default_track" in data:
                tr = str(data["default_track"]).strip().lower()
                if tr in _VALID_DEFAULT_TRACKS:
                    cfg.default_track = tr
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
            if "enable_page_cache" in data:
                cfg.enable_page_cache = bool(data["enable_page_cache"])
            if "page_cache_path" in data:
                cfg.page_cache_path = str(data["page_cache_path"] or "")
            if "pause_on_human_input" in data:
                cfg.pause_on_human_input = bool(data["pause_on_human_input"])
            if "human_input_cooldown_s" in data:
                cfg.human_input_cooldown_s = max(0.0, float(data["human_input_cooldown_s"]))
            if "cjk_clipboard_paste" in data:
                cfg.cjk_clipboard_paste = bool(data["cjk_clipboard_paste"])
            if "gemini_base_url" in data:
                cfg.gemini_base_url = str(data["gemini_base_url"])

            if "models" in data and isinstance(data["models"], dict):
                m = data["models"]
                explicit_planner = m.get("fallback_planner_model", m.get("planner_model"))
                fallback_val = str(
                    explicit_planner if explicit_planner is not None else cfg.models.fallback_planner_model
                )
                leader_raw = m.get("leader_model")
                if leader_raw is not None:
                    leader_val = str(leader_raw)
                elif explicit_planner is not None:
                    leader_val = fallback_val
                else:
                    leader_val = cfg.models.leader_model
                worker_val = str(m.get("worker_model", cfg.models.worker_model))
                cfg.models = ModelRoutingConfig(
                    live_model=str(m.get("live_model", cfg.models.live_model)),
                    decider_model=str(m.get("decider_model", cfg.models.decider_model)),
                    grounder_model=str(m.get("grounder_model", cfg.models.grounder_model)),
                    leader_model=leader_val,
                    worker_model=worker_val,
                    fallback_planner_model=fallback_val,
                )

            if "endpoints" in data and isinstance(data["endpoints"], dict):
                ep_map = data["endpoints"]
                cfg.endpoints = EndpointsConfig(
                    live=_parse_role_endpoint(ep_map.get("live")),
                    decider=_parse_role_endpoint(ep_map.get("decider")),
                    grounder=_parse_role_endpoint(ep_map.get("grounder")),
                    leader=_parse_role_endpoint(ep_map.get("leader")),
                    worker=_parse_role_endpoint(ep_map.get("worker")),
                    planner=_parse_role_endpoint(ep_map.get("planner")),
                )
                for role in _ROLES:
                    raw_ep = ep_map.get(role)
                    if isinstance(raw_ep, dict) and isinstance(raw_ep.get("model"), str) and raw_ep["model"].strip():
                        m_val = raw_ep["model"].strip()
                        if role == "live":
                            cfg.models.live_model = m_val
                        elif role == "decider":
                            cfg.models.decider_model = m_val
                        elif role == "grounder":
                            cfg.models.grounder_model = m_val
                        elif role == "leader":
                            cfg.models.leader_model = m_val
                        elif role == "worker":
                            cfg.models.worker_model = m_val
                        elif role == "planner":
                            cfg.models.fallback_planner_model = m_val
                            if not (isinstance(ep_map.get("leader"), dict) and ep_map["leader"].get("model")):
                                cfg.models.leader_model = m_val
        except Exception:
            pass

    # Environment overrides
    env_mode = environ.get("SKYGRAVITY_MODE")
    if env_mode and env_mode in ActionMode.ALL:
        cfg.default_mode = env_mode

    env_track = environ.get("SKYGRAVITY_TRACK")
    if env_track and env_track.strip().lower() in _VALID_DEFAULT_TRACKS:
        cfg.default_track = env_track.strip().lower()

    env_live = environ.get("SKYGRAVITY_LIVE_MODEL")
    if env_live:
        cfg.models.live_model = env_live

    env_decider = environ.get("SKYGRAVITY_DECIDER_MODEL")
    if env_decider:
        cfg.models.decider_model = env_decider

    env_grounder = environ.get("SKYGRAVITY_GROUNDER_MODEL")
    if env_grounder:
        cfg.models.grounder_model = env_grounder

    env_planner = environ.get("SKYGRAVITY_PLANNER_MODEL") or environ.get("SKYGRAVITY_FALLBACK_PLANNER_MODEL")
    if env_planner:
        cfg.models.fallback_planner_model = env_planner

    env_leader = environ.get("SKYGRAVITY_LEADER_MODEL")
    if env_leader:
        cfg.models.leader_model = env_leader
    elif env_planner:
        cfg.models.leader_model = env_planner

    env_worker = environ.get("SKYGRAVITY_WORKER_MODEL")
    if env_worker:
        cfg.models.worker_model = env_worker

    for role in _ROLES:
        role_upper = role.upper()
        ep_cfg: RoleEndpointConfig = getattr(cfg.endpoints, role)
        env_prov = environ.get(f"SKYGRAVITY_{role_upper}_PROVIDER")
        if env_prov and env_prov.strip():
            ep_cfg.provider = env_prov.strip()
        env_base = environ.get(f"SKYGRAVITY_{role_upper}_BASE_URL")
        if env_base and env_base.strip():
            ep_cfg.base_url = env_base.strip()
        env_key_name = environ.get(f"SKYGRAVITY_{role_upper}_API_KEY_ENV")
        if env_key_name and env_key_name.strip():
            ep_cfg.api_key_env = env_key_name.strip()

    env_bg_kbd = environ.get("SKYGRAVITY_BG_KEYBOARD_FALLBACK")
    if env_bg_kbd is not None and env_bg_kbd.strip():
        cfg.background_keyboard_fallback = env_bg_kbd.strip().lower() not in {"0", "false", "no", "off"}

    env_exclude = environ.get("SKYGRAVITY_EXCLUDE_APPS")
    if env_exclude:
        apps = [a.strip() for a in env_exclude.split(",") if a.strip()]
        if apps:
            cfg.exclude_apps = tuple(apps)

    env_page_cache = environ.get("SKYGRAVITY_PAGE_CACHE")
    if env_page_cache is not None and env_page_cache.strip():
        cfg.enable_page_cache = env_page_cache.strip().lower() not in {"0", "false", "no", "off"}

    env_page_cache_path = environ.get("SKYGRAVITY_PAGE_CACHE_PATH")
    if env_page_cache_path is not None and env_page_cache_path.strip():
        cfg.page_cache_path = env_page_cache_path.strip()

    env_pause_human = environ.get("SKYGRAVITY_PAUSE_ON_HUMAN_INPUT")
    if env_pause_human is not None and env_pause_human.strip():
        cfg.pause_on_human_input = env_pause_human.strip().lower() not in {"0", "false", "no", "off"}

    env_human_cd = environ.get("SKYGRAVITY_HUMAN_INPUT_COOLDOWN_S")
    if env_human_cd is not None and env_human_cd.strip():
        try:
            cfg.human_input_cooldown_s = max(0.0, float(env_human_cd.strip()))
        except ValueError:
            pass

    env_cjk_paste = environ.get("SKYGRAVITY_CJK_CLIPBOARD_PASTE")
    if env_cjk_paste is not None and env_cjk_paste.strip():
        cfg.cjk_clipboard_paste = env_cjk_paste.strip().lower() not in {"0", "false", "no", "off"}

    if cfg.default_mode not in ActionMode.ALL:
        cfg.default_mode = "background"
    if cfg.default_track not in _VALID_DEFAULT_TRACKS:
        cfg.default_track = "auto"

    return cfg

