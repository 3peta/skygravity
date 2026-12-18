"""Tests for SkyGravity configuration management, env overrides, paths, redaction, and plugin files."""

from __future__ import annotations

import os
import tempfile
import unittest
import json
from pathlib import Path
from unittest.mock import patch

from skygravity.config import (
    SkyGravityConfig,
    ModelRoutingConfig,
    default_config_path,
    load_config,
    DEFAULT_EXCLUDE_APPS,
)
from skygravity.core.contracts import ActionMode


class TestSkyGravityConfig(unittest.TestCase):
    def test_default_config_values(self):
        cfg = SkyGravityConfig()
        self.assertEqual(cfg.default_mode, "background")
        self.assertEqual(cfg.max_fps, 1.0)
        self.assertEqual(cfg.exclude_apps, DEFAULT_EXCLUDE_APPS)
        self.assertEqual(cfg.models.live_model, "gemini-4-live")
        self.assertEqual(cfg.models.decider_model, "gemini-decision-2")
        self.assertEqual(cfg.models.grounder_model, "gemini-3.5-flash-lite")
        self.assertEqual(cfg.models.fallback_planner_model, "gemini-4-hydrogen")

    def test_env_api_key_loading(self):
        cfg = SkyGravityConfig()
        env = {"GEMINI_API_KEY": "test-key-123"}
        self.assertEqual(cfg.gemini_api_key(env), "test-key-123")

        env2 = {"GOOGLE_API_KEY": "test-key-456"}
        self.assertEqual(cfg.gemini_api_key(env2), "test-key-456")

        env3 = {"SKYGRAVITY_GEMINI_API_KEY": "test-key-789"}
        self.assertEqual(cfg.gemini_api_key(env3), "test-key-789")

    def test_api_key_redaction_and_repr(self):
        cfg = SkyGravityConfig()
        env = {"GEMINI_API_KEY": "secret-secret"}
        pub = cfg.to_public_dict(env)
        self.assertTrue(pub["has_gemini_api_key"])
        self.assertNotIn("secret-secret", str(pub))
        self.assertNotIn("gemini_api_key", pub)

        r = repr(cfg)
        self.assertNotIn("secret-secret", r)

    def test_endpoint_header_values_are_redacted_only_in_diagnostics(self):
        cfg = SkyGravityConfig()
        cfg.endpoints.decider.extra_headers = {
            "Authorization": "synthetic-authorization",
            "X-Custom-Key": "synthetic-custom-key",
        }
        public = cfg.to_public_dict(env={})
        self.assertEqual(public["endpoints"]["decider"]["extra_headers"], {
            "Authorization": "[redacted]",
            "X-Custom-Key": "[redacted]",
        })
        endpoint = cfg.resolve_role_endpoint("decider", env={})
        self.assertNotIn("synthetic-", repr(cfg))
        self.assertNotIn("synthetic-", repr(cfg.endpoints.decider))
        self.assertNotIn("synthetic-", repr(endpoint))
        self.assertEqual(endpoint.extra_headers, cfg.endpoints.decider.extra_headers)
        self.assertEqual(endpoint.extra_headers["X-Custom-Key"], "synthetic-custom-key")

    def test_default_config_path_platforms(self):
        p_win = default_config_path("win32")
        self.assertTrue(str(p_win).endswith(os.path.join("SkyGravity", "config.toml")))

        with patch.dict(os.environ):
            os.environ.pop("XDG_CONFIG_HOME", None)
            p_posix = default_config_path("linux")
            self.assertEqual(p_posix, Path.home() / ".config" / "skygravity" / "config.toml")

            custom_dir = Path.home() / "skygravity-test-config"
            os.environ["XDG_CONFIG_HOME"] = str(custom_dir)
            self.assertEqual(default_config_path("linux"), custom_dir / "skygravity" / "config.toml")

    def test_injected_env_controls_default_config_location(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            conf = Path(tmpdir) / "skygravity" / "config.toml"
            conf.parent.mkdir()
            conf.write_text("max_fps = 2.5", encoding="utf-8")
            with patch("skygravity.config.sys.platform", "linux"):
                cfg = load_config(env={"XDG_CONFIG_HOME": tmpdir})
            self.assertEqual(cfg.max_fps, 2.5)

    def test_load_config_toml_and_env_overrides(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            toml_path = Path(tmpdir) / "config.toml"
            toml_content = """
            default_mode = "guide"
            max_fps = 2.0
            exclude_apps = ["AppA", "AppB"]

            [models]
            live_model = "custom-live"
            """
            toml_path.write_text(toml_content, encoding="utf-8")

            # Load with TOML
            cfg = load_config(toml_path, env={})
            self.assertEqual(cfg.default_mode, "guide")
            self.assertEqual(cfg.max_fps, 2.0)
            self.assertEqual(cfg.exclude_apps, ("AppA", "AppB"))
            self.assertEqual(cfg.models.live_model, "custom-live")

            # Test env overrides
            env = {
                "SKYGRAVITY_MODE": "drive",
                "SKYGRAVITY_LIVE_MODEL": "env-live",
                "SKYGRAVITY_EXCLUDE_APPS": "X1, X2",
            }
            cfg2 = load_config(toml_path, env=env)
            self.assertEqual(cfg2.default_mode, "drive")
            self.assertEqual(cfg2.models.live_model, "env-live")
            self.assertEqual(cfg2.exclude_apps, ("X1", "X2"))

    def test_plugin_and_mcp_config_files(self):
        base_dir = Path(__file__).resolve().parents[1] / ".agents" / "plugins" / "skygravity"
        plugin_json_path = base_dir / "plugin.json"
        mcp_json_path = base_dir / "mcp_config.json"

        self.assertTrue(plugin_json_path.is_file())
        with open(plugin_json_path, "r", encoding="utf-8") as f:
            p_data = json.load(f)
        self.assertEqual(p_data.get("name"), "skygravity")
        self.assertIn("author", p_data)
        self.assertIn("description", p_data)

        self.assertTrue(mcp_json_path.is_file())
        with open(mcp_json_path, "r", encoding="utf-8") as f:
            m_data = json.load(f)
        self.assertIn("mcpServers", m_data)
        self.assertIn("skygravity", m_data["mcpServers"])
        self.assertEqual(m_data["mcpServers"]["skygravity"]["command"], "skygravity")
        self.assertEqual(m_data["mcpServers"]["skygravity"]["args"], ["mcp"])


if __name__ == "__main__":
    unittest.main()
