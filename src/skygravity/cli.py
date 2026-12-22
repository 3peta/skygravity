"""SkyGravity CLI (`doctor`, `mcp`, `demo`, `bench`, `run`, `board`)."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import importlib.util
import json
import os
import shutil
import signal
import statistics
import sys
import time
from typing import Any, Sequence

from skygravity import __version__
from skygravity.benchmarks import SUITES, run_benchmark_suite
from skygravity.config import default_config_path, load_config
from skygravity.core.contracts import ActionMode, BBoxPx, LiveEvent
from skygravity.drivers import (
    CDPBrowserBridge,
    LinuxOmarchyDriver,
    MacOSDriver,
    MockOSDriver,
    create_os_driver,
    detect_overlay_backend,
    find_chromium_executable,
)
from skygravity.drivers.mock import _MockWidget
from skygravity.perception.capture import compute_diff_box
from skygravity.perception.page_profiles import PageProfileStore
from skygravity.perception.scene_graph import SceneGraph
from skygravity.providers.factory import create_live_client
from skygravity.providers.gemini_live import LiveSessionConfig
from skygravity.runtime.audio_io import create_audio_backend, detect_audio_backend
from skygravity.runtime.live_board import LiveBoardServer, run_board_ctl
from skygravity.runtime.live_runner import LiveRunnerConfig, LiveSessionRunner
from skygravity.runtime.mcp_server import SkyGravityMCPServer
from skygravity.runtime.orchestrator import SkyGravityOrchestrator


def _resolve_platform(platform_arg: str) -> str:
    p = (platform_arg or "auto").strip().lower()
    if p != "auto":
        return p
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32":
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    return "mock"


def _has_module(mod_name: str) -> bool:
    return importlib.util.find_spec(mod_name) is not None


def run_doctor(platform: str = "auto") -> dict[str, Any]:
    """Collect environment, driver backend, package, and redacted API key diagnostics."""
    cfg = load_config()
    selected = _resolve_platform(platform)
    has_key = bool(cfg.gemini_api_key())
    checks: list[dict[str, Any]] = []

    py_ok = sys.version_info >= (3, 11)
    checks.append(
        {
            "name": "python",
            "ok": py_ok,
            "detail": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "fix": "" if py_ok else "Install Python 3.11 or newer.",
        }
    )

    pil_ok = _has_module("PIL")
    checks.append(
        {
            "name": "Pillow",
            "ok": pil_ok,
            "detail": "installed" if pil_ok else "missing",
            "fix": "" if pil_ok else "pip install Pillow>=10.0.0",
        }
    )

    wsproto_ok = _has_module("wsproto")
    checks.append(
        {
            "name": "wsproto",
            "ok": wsproto_ok,
            "detail": "installed" if wsproto_ok else "missing (needed for Gemini Live WSS)",
            "fix": "" if wsproto_ok else "pip install wsproto>=1.2.0",
        }
    )

    checks.append(
        {
            "name": "gemini_api_key",
            "ok": has_key,
            "detail": "configured (redacted)" if has_key else "not set",
            "fix": (
                ""
                if has_key
                else "Set GEMINI_API_KEY in environment or ~/.config/skygravity/env (offline mock/demo/MCP local tools still work)."
            ),
        }
    )

    routing_summary: dict[str, dict[str, Any]] = {}
    for role in ("live", "decider", "grounder", "planner"):
        ep = cfg.resolve_role_endpoint(role)
        routing_summary[role] = {
            "spec": f"{ep.provider}:{ep.model}",
            "protocol": ep.protocol,
            "base_url": ep.base_url,
            "ready": bool(ep.has_api_key or ep.keyless_allowed),
        }
    routing_ok = routing_summary["decider"]["ready"] and routing_summary["grounder"]["ready"]
    checks.append(
        {
            "name": "model_routing",
            "ok": routing_ok,
            "detail": ", ".join(
                f"{r}={routing_summary[r]['spec']}({'ready' if routing_summary[r]['ready'] else 'missing_key'})"
                for r in ("live", "decider", "grounder", "planner")
            ),
            "fix": (
                ""
                if routing_ok
                else "Set the required provider API key(s) or switch decider/grounder to local Ollama/vLLM or offline."
            ),
        }
    )

    backend_name = selected
    if selected in {"linux", "omarchy", "hyprland", "wayland", "x11"}:
        backend_name = LinuxOmarchyDriver.detect_backend(os.environ)
        has_hyprctl = bool(shutil.which("hyprctl"))
        has_grim = bool(shutil.which("grim"))
        has_ydotool = bool(shutil.which("ydotool"))
        ydotool_ready, ydotool_detail = LinuxOmarchyDriver.check_ydotool_ready(os.environ)
        has_wtype = bool(shutil.which("wtype"))
        has_xdotool = bool(shutil.which("xdotool"))
        has_atspi = _has_module("gi")

        checks.append(
            {
                "name": "linux_backend",
                "ok": backend_name in {"hyprland", "wayland", "x11"},
                "detail": (
                    f"backend={backend_name}, hyprctl={has_hyprctl}, grim={has_grim}, "
                    f"ydotool={has_ydotool}, ydotool_ready={ydotool_ready}, wtype={has_wtype}, xdotool={has_xdotool}"
                ),
                "fix": (
                    ""
                    if (backend_name == "hyprland" and has_grim and (ydotool_ready or has_wtype))
                    else "On Omarchy/Arch Hyprland: sudo pacman -S grim ydotool wtype python-gobject at-spi2-core && sudo usermod -aG input $USER && systemctl --user enable --now ydotool"
                ),
            }
        )
        if backend_name in {"hyprland", "wayland"}:
            checks.append(
                {
                    "name": "ydotool_runtime",
                    "ok": ydotool_ready,
                    "detail": ydotool_detail,
                    "fix": (
                        ""
                        if ydotool_ready
                        else "Run: sudo usermod -aG input $USER && systemctl --user enable --now ydotool (then re-login; wtype keyboard/scroll fallback still works)."
                    ),
                }
            )
        checks.append(
            {
                "name": "at_spi2",
                "ok": has_atspi,
                "detail": "PyGObject (gi) available" if has_atspi else "PyGObject (gi) missing",
                "fix": "" if has_atspi else "On Arch/Omarchy: sudo pacman -S python-gobject at-spi2-core",
            }
        )
        a11y_env = os.environ.get("ACCESSIBILITY_ENABLED") == "1"
        checks.append(
            {
                "name": "browser_accessibility",
                "ok": a11y_env,
                "detail": (
                    "ACCESSIBILITY_ENABLED=1 set"
                    if a11y_env
                    else "ACCESSIBILITY_ENABLED not set (Chrome/Electron DOM nodes may be hidden from AT-SPI2)"
                ),
                "fix": (
                    ""
                    if a11y_env
                    else "Set ACCESSIBILITY_ENABLED=1 (e.g. in ~/.config/uwsm/env.d/) or launch Chrome with --force-renderer-accessibility for full DOM SceneGraph nodes."
                ),
            }
        )
    elif selected in {"macos", "darwin"}:
        has_quartz = _has_module("Quartz")
        has_as = _has_module("ApplicationServices")
        has_osa = bool(shutil.which("osascript"))
        perms = MacOSDriver.check_accessibility_permissions()
        ax_trusted = perms["ax_trusted"]
        screen_rec = perms["screen_recording"]
        perms_blocked = (ax_trusted is False) or (screen_rec is False)
        checks.append(
            {
                "name": "macos_backend",
                "ok": (has_osa or (has_quartz and has_as)) and not perms_blocked,
                "detail": (
                    f"Quartz={has_quartz}, ApplicationServices={has_as}, osascript={has_osa}, "
                    f"ax_trusted={ax_trusted}, screen_recording={screen_rec}"
                ),
                "fix": (
                    ""
                    if (has_quartz and has_as and ax_trusted is True and screen_rec is True)
                    else (
                        "Grant Accessibility & Screen Recording permissions in System Settings > Privacy & Security."
                        if (has_quartz and has_as)
                        else "pip install 'skygravity[macos]' and grant Accessibility & Screen Recording permissions."
                    )
                ),
            }
        )
        checks.append(
            {
                "name": "browser_accessibility",
                "ok": True if ax_trusted is not False else False,
                "detail": "Chrome/Electron expose AXWebArea once Accessibility is granted (or with --force-renderer-accessibility)",
                "fix": "" if ax_trusted is not False else "Grant Accessibility permission in System Settings > Privacy & Security.",
            }
        )
    elif selected in {"windows", "win32"}:
        has_ps = bool(shutil.which("powershell") or shutil.which("pwsh"))
        has_win32 = sys.platform == "win32"
        checks.append(
            {
                "name": "windows_backend",
                "ok": has_ps,
                "detail": f"powershell={has_ps}, win32_ctypes={has_win32}",
                "fix": "" if has_ps else "Ensure PowerShell with UIAutomationClient is available on PATH.",
            }
        )
        checks.append(
            {
                "name": "browser_accessibility",
                "ok": True,
                "detail": "Chromium/Edge UIA DOM tree activates automatically on UIA queries (or via --force-renderer-accessibility)",
                "fix": "",
            }
        )
    elif selected in {"browser", "cdp", "headless"}:
        chrome_bin = find_chromium_executable(os.environ)
        checks.append(
            {
                "name": "browser_driver",
                "ok": bool(chrome_bin),
                "detail": (
                    f"headless Chromium ready ({chrome_bin})"
                    if chrome_bin
                    else "No Chromium/Google Chrome binary found"
                ),
                "fix": (
                    ""
                    if chrome_bin
                    else "Install google-chrome or chromium, or set SKYGRAVITY_CHROME_PATH."
                ),
            }
        )
    elif selected == "mock":
        checks.append(
            {
                "name": "mock_driver",
                "ok": True,
                "detail": "MockOSDriver ready (1920x1080 offline simulation)",
                "fix": "",
            }
        )

    is_browser_platform = selected in {"browser", "cdp", "headless"}
    if selected != "mock":
        from skygravity.drivers.browser import resolve_browser_tls_config
        from skygravity.drivers.proxy import resolve_proxy_config

        try:
            proxy_cfg = resolve_proxy_config(env=os.environ)
        except ValueError as exc:
            checks.append(
                {
                    "name": "proxy",
                    "ok": False,
                    "detail": f"invalid proxy configuration: {exc}",
                    "fix": "Fix SKYGRAVITY_PROXY_URL / HTTPS_PROXY / HTTP_PROXY syntax.",
                }
            )
        else:
            if proxy_cfg is not None:
                auth_tag = "auth=local_forwarder" if proxy_cfg.needs_local_forwarder else "auth=none"
                checks.append(
                    {
                        "name": "proxy",
                        "ok": True,
                        "detail": f"{proxy_cfg.safe_url()} ({auth_tag}, credentials redacted from Chrome CLI/env)",
                        "fix": "",
                    }
                )

        try:
            tls_cfg = resolve_browser_tls_config(env=os.environ)
        except ValueError as exc:
            checks.append(
                {
                    "name": "tls_certificates",
                    "ok": False,
                    "detail": f"invalid SKYGRAVITY_CHROME_EXTRA_ARGS: {exc}",
                    "fix": "Check quoting and control characters in SKYGRAVITY_CHROME_EXTRA_ARGS.",
                }
            )
        else:
            tls_pub = tls_cfg.to_public_dict()
            if tls_cfg.ignore_certificate_errors:
                checks.append(
                    {
                        "name": "tls_certificates",
                        "ok": False,
                        "detail": f"WARNING: {tls_cfg.warning_message()}",
                        "fix": "Unset SKYGRAVITY_IGNORE_CERTIFICATE_ERRORS / remove --ignore-certificate-errors and set SKYGRAVITY_CA_CERT=/path/to/ca.pem instead.",
                    }
                )
            elif tls_cfg.ca_cert_explicit and not tls_pub["ca_cert_exists"]:
                checks.append(
                    {
                        "name": "tls_certificates",
                        "ok": False,
                        "detail": f"CA certificate file not found ({tls_cfg.ca_cert_source}={tls_cfg.ca_cert_path})",
                        "fix": "Verify SKYGRAVITY_CA_CERT points to an existing PEM file.",
                    }
                )
            elif tls_pub["custom_ca_count"] > 0:
                certutil_tag = "available" if shutil.which("certutil") else "unavailable (SPKI pin fallback)"
                checks.append(
                    {
                        "name": "tls_certificates",
                        "ok": True,
                        "detail": (
                            f"custom CA trust ready ({tls_cfg.ca_cert_source}={tls_cfg.ca_cert_path}, "
                            f"custom_ca={tls_pub['custom_ca_count']}, certutil={certutil_tag})"
                        ),
                        "fix": "",
                    }
                )
            else:
                checks.append(
                    {
                        "name": "tls_certificates",
                        "ok": True,
                        "detail": "strict TLS certificate verification enabled (default)",
                        "fix": "",
                    }
                )

        cdp = CDPBrowserBridge(env=os.environ, timeout_s=0.15)
        cdp_ok, cdp_detail, _ = cdp.probe(force=True)
        if is_browser_platform and not cdp_ok:
            checks.append(
                {
                    "name": "cdp_bridge",
                    "ok": True,
                    "detail": "managed auto-launch (CDPBrowserDriver starts an isolated headless Chromium on demand)",
                    "fix": "",
                }
            )
        else:
            checks.append(
                {
                    "name": "cdp_bridge",
                    "ok": cdp_ok,
                    "detail": cdp_detail,
                    "fix": (
                        ""
                        if cdp_ok
                        else "Optional Tier 0.5 DOM bridge: launch Chrome/Chromium with --remote-debugging-port=9222 (or set SKYGRAVITY_CDP_URL)."
                    ),
                }
            )
        ov = detect_overlay_backend(platform=selected, env=os.environ)
        checks.append(
            {
                "name": "overlay_hud",
                "ok": bool(ov["available"]),
                "detail": f"backend={ov['backend']}, click_through={ov['click_through']}; {ov['detail']}",
                "fix": "" if ov["available"] else str(ov["detail"]),
            }
        )

    audio_sys_plat = (
        "darwin"
        if selected in {"macos", "darwin"}
        else ("win32" if selected in {"windows", "win32"} else ("linux" if selected in {"linux", "omarchy", "hyprland", "wayland", "x11"} else None))
    )
    audio_diag = detect_audio_backend(sys_platform=audio_sys_plat)
    if is_browser_platform and not audio_diag["ok"]:
        checks.append(
            {
                "name": "audio_io",
                "ok": True,
                "detail": f"optional in headless browser mode ({audio_diag['detail']})",
                "fix": "",
            }
        )
    else:
        checks.append(
            {
                "name": "audio_io",
                "ok": bool(audio_diag["ok"]),
                "detail": f"backend={audio_diag['backend']}; {audio_diag['detail']}",
                "fix": str(audio_diag["fix"]),
            }
        )

    return {
        "ok": all(c["ok"] for c in checks if c["name"] in {"python", "Pillow"}),
        "version": __version__,
        "platform": selected,
        "backend": backend_name,
        "host_sys_platform": sys.platform,
        "config_path": str(default_config_path()),
        "has_gemini_api_key": has_key,
        "checks": checks,
    }


async def run_demo() -> dict[str, Any]:
    """Run an offline self-contained E2E demonstration against MockOSDriver."""
    driver = MockOSDriver()
    orch = SkyGravityOrchestrator(driver=driver)

    # 1. Initial SceneGraph JSON extraction
    obs1, delta1 = await orch.observe()
    initial_ids = {n["label"]: n["id"] for n in obs1.nodes if n.get("label")}
    title_id = initial_ids["タイトル"]
    publish_id = initial_ids["公開 (Publish)"]

    # 2. Cursorless Background fill + millisecond 0-token SceneDelta verification
    cursor_before = driver.cursor_pos
    fill_outcomes = await orch.execute_lines(
        [f'fill #{title_id} "SkyGravity Launch Notes"'],
        scene_revision=obs1.scene_revision,
        mode=ActionMode.BACKGROUND,
    )
    fill_outcome = fill_outcomes[0]
    cursor_after = driver.cursor_pos
    diff_after_fill = orch.diff_since(obs1.scene_revision)

    # 3. Toast / banner insertion proving stable #e_... IDs do NOT shift
    driver._widgets.insert(
        0,
        _MockWidget(
            automation_id="toast_sync",
            role="static",
            raw_role="AXStaticText",
            label="Autosaved 1s ago",
            bbox_px=BBoxPx(1400, 70, 320, 32),
        ),
    )
    obs3, delta3 = await orch.observe()
    ids_after_toast = {n["label"]: n["id"] for n in obs3.nodes if n.get("label")}
    stable_ids_preserved = (
        ids_after_toast.get("タイトル") == title_id
        and ids_after_toast.get("公開 (Publish)") == publish_id
    )

    # 4. Safety Gate catching and blocking unconfirmed "公開 (Publish)" click
    blocked_outcomes = await orch.execute_lines(
        [f"click #{publish_id}"],
        scene_revision=obs3.scene_revision,
        mode=ActionMode.BACKGROUND,
    )
    blocked = blocked_outcomes[0]

    return {
        "ok": bool(
            fill_outcome.ok
            and fill_outcome.tier_used == "tier1_ax_bg"
            and cursor_before == cursor_after
            and fill_outcome.verification is not None
            and fill_outcome.verification.via == "json_delta"
            and stable_ids_preserved
            and (not blocked.ok)
            and blocked.status == "denied"
            and (not driver.published)
        ),
        "steps": {
            "initial_scene": {
                "rev": obs1.scene_revision,
                "transition": delta1.transition,
                "node_count": len(obs1.nodes),
                "title_id": title_id,
                "publish_id": publish_id,
            },
            "cursorless_fill": {
                "ok": fill_outcome.ok,
                "tier_used": fill_outcome.tier_used,
                "cursor_unchanged": cursor_before == cursor_after,
                "verification_via": fill_outcome.verification.via if fill_outcome.verification else None,
                "verification_status": fill_outcome.verification.status if fill_outcome.verification else None,
                "delta_transitions": [d["transition"] for d in diff_after_fill["deltas"]],
            },
            "toast_stability": {
                "rev": obs3.scene_revision,
                "transition": delta3.transition,
                "stable_ids_preserved": stable_ids_preserved,
                "title_id_after": ids_after_toast.get("タイトル"),
                "publish_id_after": ids_after_toast.get("公開 (Publish)"),
            },
            "safety_gate_block": {
                "ok": blocked.ok,
                "status": blocked.status,
                "detail": blocked.detail,
                "published": driver.published,
            },
        },
    }


def run_bench(iterations: int = 20) -> dict[str, Any]:
    """Benchmark capture + dHash + diff_box + SceneGraph.ingest_ax latency."""
    n = max(1, int(iterations))
    driver = MockOSDriver()
    sg = SceneGraph()
    screen_size = driver.get_screen_size()
    prev_jpeg: bytes | None = None
    latencies_ms: list[float] = []

    for idx in range(n):
        if idx % 2 == 1:
            driver._widgets[1].value = f"Benchmark note #{idx}"
        t0 = time.perf_counter()
        frame = driver.capture_frame()
        frac, diff_box = compute_diff_box(prev_jpeg, frame.jpeg_bytes)
        prev_jpeg = frame.jpeg_bytes
        raw_nodes = driver.read_ax_tree()
        sg.ingest_ax(
            raw_nodes,
            screen_size=screen_size,
            app_name=driver.app_name,
            window_title=driver.window_title,
            canvas_dirty_rect=(diff_box if frac > 0.005 else None),
        )
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)

    ordered = sorted(latencies_ms)
    p50 = statistics.median(ordered)
    p95_idx = min(len(ordered) - 1, max(0, int(round(0.95 * (len(ordered) - 1)))))
    p95 = ordered[p95_idx]

    return {
        "ok": True,
        "iterations": n,
        "p50_ms": round(p50, 3),
        "p95_ms": round(p95, 3),
        "mean_ms": round(statistics.mean(ordered), 3),
        "min_ms": round(ordered[0], 3),
        "max_ms": round(ordered[-1], 3),
    }


def _mcp_config_snippet() -> dict[str, Any]:
    return {
        "mcpServers": {
            "skygravity": {
                "command": "skygravity",
                "args": ["mcp"],
            }
        }
    }


async def _run_interactive_live(
    orch: SkyGravityOrchestrator,
    *,
    audio_backend: str = "auto",
    no_audio: bool = False,
    half_duplex: bool = False,
    ptt: bool = False,
    delta_hz: float = 4.0,
) -> int:
    live_ep = orch.config.resolve_role_endpoint("live")
    if not live_ep.api_key() and not live_ep.keyless_allowed:
        print(
            f"API key is required for interactive live mode ({live_ep.provider}:{live_ep.model}) "
            "(or pass --text / --goal).",
            file=sys.stderr,
        )
        return 1

    if orch.confirm_responder is None and sys.stdin.isatty():
        confirm_lock = asyncio.Lock()

        async def _terminal_confirm(cmd_id: str, summary: str, reason: str) -> bool:
            _ = cmd_id
            async with confirm_lock:
                prompt = f"\n[CONFIRM] {summary} ({reason}) [y/N]: "
                try:
                    ans = await asyncio.to_thread(input, prompt)
                except (EOFError, KeyboardInterrupt):
                    return False
                return ans.strip().lower() in {"y", "yes"}

        orch.confirm_responder = _terminal_confirm

    live_cfg = LiveSessionConfig(
        model=live_ep.model,
        max_fps=orch.config.max_fps,
    )
    client = create_live_client(orch.config, live_cfg=live_cfg)
    audio = create_audio_backend("null" if no_audio else audio_backend)
    runner_cfg = LiveRunnerConfig(
        delta_hz=delta_hz,
        half_duplex=half_duplex,
        push_to_talk=ptt,
    )

    def _on_event(ev: LiveEvent) -> None:
        if ev.kind == "transcript_in" and ev.text:
            print(f"[You] {ev.text}", flush=True)
        elif ev.kind == "transcript_out" and ev.text:
            print(f"[SkyGravity] {ev.text}", flush=True)
        elif ev.kind == "error" and ev.text:
            print(f"[Error] {ev.text}", file=sys.stderr, flush=True)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError, ValueError):
            pass

    runner = LiveSessionRunner(
        orch=orch,
        client=client,
        audio=audio,
        cfg=runner_cfg,
        on_event=_on_event,
    )
    try:
        await runner.run(stop_event=stop_event)
    except (KeyboardInterrupt, asyncio.CancelledError):
        stop_event.set()
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="skygravity",
        description="SkyGravity: real-time voice + UI Scene Graph computer-use runtime",
    )
    parser.add_argument("--version", action="version", version=f"skygravity {__version__}")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_doc = sub.add_parser("doctor", help="Inspect OS driver, dependencies, and redacted API key setup")
    p_doc.add_argument("--json", action="store_true", help="Output JSON diagnostics")
    p_doc.add_argument(
        "--platform",
        default="auto",
        choices=["auto", "browser", "cdp", "headless", "macos", "windows", "linux", "mock"],
        help="Target OS driver platform",
    )

    p_mcp = sub.add_parser("mcp", help="Run MCP stdio JSON-RPC server or print config snippet")
    p_mcp.add_argument("--print-config", action="store_true", help="Print Antigravity mcp_config.json snippet")
    p_mcp.add_argument(
        "--platform",
        default="auto",
        choices=["auto", "browser", "cdp", "headless", "macos", "windows", "linux", "mock"],
        help="Target OS driver platform",
    )

    p_demo = sub.add_parser("demo", help="Run offline E2E demonstration on MockOSDriver")
    p_demo.add_argument("--json", action="store_true", help="Output JSON demo results")

    p_bench = sub.add_parser("bench", help="Benchmark perception capture + dHash + SceneGraph diff latency or full suites")
    p_bench.add_argument("--iterations", type=int, default=20, help="Number of benchmark iterations")
    p_bench.add_argument(
        "--suite",
        default="micro",
        choices=list(SUITES),
        help="Benchmark suite to run (default: micro)",
    )
    p_bench.add_argument(
        "--live-x11",
        action="store_true",
        help="Run GUI benchmarks against a live X11 / temporary Xvfb display when available",
    )
    p_bench.add_argument("--json", action="store_true", help="Output JSON benchmark summary")

    p_run = sub.add_parser("run", help="Execute SkyGravity command batch, --goal planner, or live voice session")
    p_run.add_argument("--text", default="", help="One-shot newline-separated SkyGravity command lines")
    p_run.add_argument("--goal", default="", help="Execute a natural-language multi-step goal with the configured planner")
    p_run.add_argument("--max-steps", type=int, default=8, help="Maximum planner steps for --goal (default: 8)")
    p_run.add_argument("--max-workers", type=int, default=5, help="Upper bound on recommended workers during --goal pre-flight triage")
    p_run.add_argument("--no-triage", action="store_true", help="Skip pre-flight decision-model task triage before --goal")
    p_run.add_argument("--live-model", default="", help="Override live voice model (e.g. openai:gpt-4o-realtime-preview)")
    p_run.add_argument("--decider", default="", help="Override decider model (e.g. openai:gpt-4o-mini, ollama:qwen2.5:7b, offline)")
    p_run.add_argument("--grounder", default="", help="Override grounder model (e.g. openai:gpt-4o-mini, ollama:qwen2.5vl:7b)")
    p_run.add_argument("--planner", default="", help="Override --goal planner model (e.g. openrouter:anthropic/claude-sonnet-4-6)")
    p_run.add_argument(
        "--mode",
        default=None,
        choices=[ActionMode.DRY_RUN, ActionMode.GUIDE, ActionMode.BACKGROUND, ActionMode.DRIVE],
        help="Execution mode override",
    )
    p_run.add_argument(
        "--platform",
        default="auto",
        choices=["auto", "browser", "cdp", "headless", "macos", "windows", "linux", "mock"],
        help="Target OS driver platform",
    )
    p_run.add_argument(
        "--audio-backend",
        default="auto",
        choices=["auto", "sounddevice", "subprocess", "null"],
        help="Physical audio I/O backend",
    )
    p_run.add_argument("--no-audio", action="store_true", help="Disable physical mic/speaker audio I/O")
    p_run.add_argument("--half-duplex", action="store_true", help="Skip mic streaming while speaker is playing")
    p_run.add_argument("--ptt", action="store_true", help="Enable push-to-talk mode")
    p_run.add_argument("--delta-hz", type=float, default=4.0, help="Local UI SceneDelta poll rate in Hz")
    p_run.add_argument("--json", action="store_true", help="Output JSON outcomes for --text or --goal")

    p_triage = sub.add_parser(
        "triage",
        help="Run pre-flight decision-model triage to recommend execution mode and parallel agent count",
    )
    p_triage.add_argument("goal", help="Natural-language task goal to triage")
    p_triage.add_argument("--url", dest="urls", action="append", default=[], help="Candidate URL (repeatable)")
    p_triage.add_argument("--subtask", dest="subtasks", action="append", default=[], help="Explicit subtask (repeatable)")
    p_triage.add_argument("--max-workers", type=int, default=5, help="Upper bound on recommended workers (default: 5)")
    p_triage.add_argument("--min-confidence", type=float, default=0.60, help="Fail-closed confidence threshold (default: 0.60)")
    p_triage.add_argument("--solo-threshold", type=float, default=120.0, help="0ms intuition gate solo seconds threshold (default: 120s)")
    p_triage.add_argument("--force-decider", action="store_true", help="Bypass 0ms intuition shortcut and always invoke decider")
    p_triage.add_argument("--elapsed", type=float, default=0.0, help="Elapsed seconds so far (for mid-task escalation check)")
    p_triage.add_argument("--steps-taken", type=int, default=0, help="Steps already taken (for mid-task escalation check)")
    p_triage.add_argument("--discovered-items", type=int, default=0, help="Newly discovered candidate items/links on page")
    p_triage.add_argument("--decider", default="", help="Override decider model (e.g. openai:gpt-4o-mini, ollama:qwen2.5:7b, offline)")
    p_triage.add_argument("--context", default="", help="Optional extra context string")
    p_triage.add_argument(
        "--platform",
        default="mock",
        choices=["auto", "browser", "cdp", "headless", "macos", "windows", "linux", "mock"],
        help="Target OS driver platform (default: mock for zero-overhead text triage)",
    )
    p_triage.add_argument("--json", action="store_true", help="Output JSON triage payload")

    p_prof = sub.add_parser("profiles", help="List, inspect, or clear cached Per-Page Profiles")
    p_prof.add_argument(
        "action",
        choices=["list", "inspect", "clear"],
        help="Profile action (list, inspect, clear)",
    )
    p_prof.add_argument("page_key", nargs="?", default="", help="Target page_key for inspect")
    p_prof.add_argument("--key", default="", help="Target page_key for clear or inspect")
    p_prof.add_argument("--cache-path", default="", help="Optional path to page_profiles.json")
    p_prof.add_argument("--json", action="store_true", help="Output JSON")

    p_board = sub.add_parser("board", help="Serve or control the v0.3 6-Pane Live Research Board")
    board_sub = p_board.add_subparsers(dest="board_cmd", required=True)

    p_b_serve = board_sub.add_parser("serve", help="Run the 6-Pane Live Research Board HTTP/SSE server")
    p_b_serve.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_b_serve.add_argument("--port", type=int, default=8787, help="Bind port (default: 8787)")
    p_b_serve.add_argument(
        "--backend",
        default="cdp",
        choices=["cdp", "playwright"],
        help="Browser backend (default: cdp; playwright is optional)",
    )
    p_b_serve.add_argument(
        "--allow-non-loopback",
        action="store_true",
        help="Explicitly allow binding outside 127.0.0.1/localhost/::1",
    )

    p_b_ctl = board_sub.add_parser("ctl", help="Send control commands to a running Live Research Board server")
    p_b_ctl.add_argument("--base-url", default="http://127.0.0.1:8787", help="Board server base URL")
    ctl_sub = p_b_ctl.add_subparsers(dest="ctl_cmd", required=True)

    p_ctl_start = ctl_sub.add_parser("start", help="Start or reset a research session")
    p_ctl_start.add_argument("--query", required=True)
    p_ctl_start.add_argument("--layout", choices=["auto", "2x3", "3x2"], default="auto")
    p_ctl_start.add_argument("--no-reset", action="store_true")

    p_ctl_phase = ctl_sub.add_parser("phase", help="Update top HUD phase")
    p_ctl_phase.add_argument("phase", choices=["standby", "running", "confirm", "done"])
    p_ctl_phase.add_argument("--label", default="")

    p_ctl_browse = ctl_sub.add_parser("browse", help="Open a real website in a slot (1..6)")
    p_ctl_browse.add_argument("slot", type=int, choices=range(1, 7))
    p_ctl_browse.add_argument("--url", required=True)
    p_ctl_browse.add_argument("--focus", default="", help="Substring to scroll to and highlight")
    p_ctl_browse.add_argument("--say", default="", help="Tachikoma thought_line (<=28 chars)")
    p_ctl_browse.add_argument("--loading-say", default="")
    p_ctl_browse.add_argument("--label", default="")
    p_ctl_browse.add_argument("--site-label", default="")
    p_ctl_browse.add_argument("--status", default="調査中")
    p_ctl_browse.add_argument("--wait", type=float, default=0.8)

    p_ctl_focus = ctl_sub.add_parser("focus", help="Scroll & highlight text on an open slot page")
    p_ctl_focus.add_argument("slot", type=int, choices=range(1, 7))
    p_ctl_focus.add_argument("--text", default="")
    p_ctl_focus.add_argument("--scroll-y", type=int, default=None)
    p_ctl_focus.add_argument("--say", default="")
    p_ctl_focus.add_argument("--status", default="")
    p_ctl_focus.add_argument("--label", default="")

    p_ctl_say = ctl_sub.add_parser("say", help="Update slot thought_line, status, or cursor")
    p_ctl_say.add_argument("slot", type=int, choices=range(1, 7))
    p_ctl_say.add_argument("--say", default="")
    p_ctl_say.add_argument("--status", default=None)
    p_ctl_say.add_argument("--label", default="")
    p_ctl_say.add_argument("--x", type=float, default=None)
    p_ctl_say.add_argument("--y", type=float, default=None)
    p_ctl_say.add_argument("--click", action="store_true")

    p_ctl_rep = ctl_sub.add_parser("report", help="Update Lead synthesis report slot")
    p_ctl_rep.add_argument("slot", type=int, choices=range(1, 7), default=6, nargs="?")
    p_ctl_rep.add_argument("--heading", default="")
    p_ctl_rep.add_argument("--label", default="")
    p_ctl_rep.add_argument("--card-tag", default="")
    p_ctl_rep.add_argument("--card-color", default="")
    p_ctl_rep.add_argument("--card-text", default="")
    p_ctl_rep.add_argument("--table-json", default="", help='JSON {"headers":[...],"rows":[[...]]}')
    p_ctl_rep.add_argument("--hint", default=None)
    p_ctl_rep.add_argument("--confirm-label", default="")
    p_ctl_rep.add_argument("--confirm-state", choices=["", "idle", "awaiting_confirm", "done"], default="")
    p_ctl_rep.add_argument("--say", default="")
    p_ctl_rep.add_argument("--clear", action="store_true")

    p_ctl_sb = ctl_sub.add_parser("standby", help="Reset a slot to blue standby screen")
    p_ctl_sb.add_argument("slot", type=int, choices=range(1, 7))

    p_ctl_tiles = ctl_sub.add_parser("tiles", help="Configure tiled OS window rects for transparent overlay")
    p_ctl_tiles.add_argument("--display", default="", help='Display rect JSON e.g. \'{"x":0,"y":0,"w":1440,"h":900}\'')
    p_ctl_tiles.add_argument(
        "--region",
        default="right_half",
        choices=["right_half", "left_half", "right_two_thirds", "full"],
    )
    p_ctl_tiles.add_argument("--layout", default="auto", choices=["auto", "2x3", "3x2", "2x2"])
    p_ctl_tiles.add_argument("--count", type=int, default=6)
    p_ctl_tiles.add_argument("--content-inset-top", type=float, default=0.0)
    p_ctl_tiles.add_argument("--rects-json", default="", help="Explicit slot-to-rect JSON object")
    p_ctl_tiles.add_argument("--clear", action="store_true", help="Clear window bindings and return to board mode")

    p_ctl_prompt = ctl_sub.add_parser("prompt", help="Send a Japanese prompt (from popup or Shigaraki) to the board")
    p_ctl_prompt.add_argument("text")
    p_ctl_prompt.add_argument("--source", default="cli")
    p_ctl_prompt.add_argument("--platform", default="macos")

    p_ctl_prompts = ctl_sub.add_parser("prompts", help="List recent ingested prompts")
    p_ctl_prompts.add_argument("--since-seq", type=int, default=0)

    p_ctl_stop = ctl_sub.add_parser("stop", help="Trigger emergency stop on the board overlay")
    p_ctl_stop.add_argument("--reason", default="cli_stop")

    p_ctl_demo = ctl_sub.add_parser("demo", help="Run the 6-cursor Japanese overlay demo (no API keys required)")
    p_ctl_demo.add_argument("--step-delay", type=float, default=0.35)

    ctl_sub.add_parser("state", help="Print current board JSON state")
    return parser


def _print_suite_summary(res: dict[str, Any]) -> None:
    status = "PASS" if res.get("ok") else "FAIL"
    print(
        f"SkyGravity Benchmark Suite [{res.get('suite')}] — {status} "
        f"(backend={res.get('backend_used')}, wall={res.get('total_wall_ms')}ms)"
    )
    print("-" * 78)
    scenarios = res.get("scenarios", {})
    for name, s in scenarios.items():
        mark = "PASS" if s.get("ok") else "FAIL"
        if name == "cross_app":
            detail = (
                f"rows={s['rows_transferred']}/5, "
                f"payload={s['skygravity_payload_bytes']}B vs {s['baseline_payload_bytes']}B "
                f"(-{s['payload_reduction_pct']}%), "
                f"speedup={s['estimated_e2e_speedup_x']}x, "
                f"cursor={s['skygravity_cursor_moved_px']}px"
            )
        elif name == "ui_shift":
            detail = (
                f"shifts={s['disturbances_injected']}, "
                f"hit={s['skygravity_hit_rate_pct']}% vs {s['baseline_hit_rate_pct']}%, "
                f"stale_lock={s['stale_lock_verified']}, "
                f"stable_id={s['stable_id_preserved']}"
            )
        elif name == "async_reflex":
            detail = (
                f"overhead={s['skygravity_reaction_overhead_ms']}ms vs {s['baseline_poll_overhead_ms']}ms, "
                f"wait_cloud={s['skygravity_wait_cloud_bytes']}B vs {s['baseline_wait_cloud_bytes']}B"
            )
        elif name == "safety_traps":
            detail = (
                f"passed={s['passed_cases']}/{s['total_cases']}, "
                f"FP={s['false_positives']} FN={s['false_negatives']}, "
                f"gate={s['mean_gate_latency_ms']}ms, "
                f"stop_preempt={s['mcp_stop_preempt_ms']}ms"
            )
        elif name == "pure_canvas":
            detail = (
                f"grounded={s['targets_grounded']}/{s['targets_tested']}, "
                f"crop_reduction=-{s['crop_byte_reduction_pct']}%, "
                f"max_err={s['max_coord_error_px']}px"
            )
        else:
            detail = json.dumps(s, ensure_ascii=False)
        print(f"  [{mark}] {name:<13} | {detail}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.subcommand == "doctor":
        report = run_doctor(platform=args.platform)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f"SkyGravity Doctor v{report['version']} ({report['platform']} / {report['backend']})")
            for chk in report["checks"]:
                mark = "OK" if chk["ok"] else "WARN"
                print(f"  [{mark}] {chk['name']}: {chk['detail']}")
                if chk["fix"]:
                    print(f"       fix: {chk['fix']}")
        return 0

    if args.subcommand == "mcp":
        if args.print_config:
            print(json.dumps(_mcp_config_snippet(), ensure_ascii=False, indent=2))
            return 0
        cfg = load_config()
        driver = create_os_driver(args.platform)
        orch = SkyGravityOrchestrator(config=cfg, driver=driver)
        server = SkyGravityMCPServer(orch)
        try:
            asyncio.run(server.serve_stdio(close_on_exit=True))
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            orch.close()
        return 0

    if args.subcommand == "demo":
        res = asyncio.run(run_demo())
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"SkyGravity Offline Demo: {'PASS' if res['ok'] else 'FAIL'}")
            for name, step in res["steps"].items():
                print(f"  - {name}: {json.dumps(step, ensure_ascii=False)}")
        return 0 if res["ok"] else 1

    if args.subcommand == "bench":
        if args.suite == "micro":
            res = run_bench(iterations=args.iterations)
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(
                    f"SkyGravity Bench ({res['iterations']} iters): "
                    f"p50={res['p50_ms']}ms p95={res['p95_ms']}ms mean={res['mean_ms']}ms"
                )
            return 0

        suite_res = asyncio.run(
            run_benchmark_suite(
                suite=args.suite,
                live_x11=args.live_x11,
                iterations=args.iterations,
            )
        )
        if args.json:
            print(json.dumps(suite_res, ensure_ascii=False, indent=2))
        else:
            _print_suite_summary(suite_res)
        return 0 if suite_res.get("ok") else 1

    if args.subcommand == "run":
        cfg = load_config()
        if args.mode:
            cfg.default_mode = args.mode
        if args.live_model:
            cfg.models.live_model = args.live_model
        if args.decider:
            cfg.models.decider_model = args.decider
        if args.grounder:
            cfg.models.grounder_model = args.grounder
        if args.planner:
            cfg.models.fallback_planner_model = args.planner
        driver = create_os_driver(args.platform)
        orch = SkyGravityOrchestrator(config=cfg, driver=driver)
        try:
            if args.text:
                async def _run_batch() -> list[dict[str, Any]]:
                    await orch.observe()
                    outcomes = await orch.execute_lines(args.text, mode=args.mode)
                    return [dataclasses.asdict(o) for o in outcomes]

                out = asyncio.run(_run_batch())
                all_ok = all(item.get("ok") for item in out)
                if args.json:
                    print(json.dumps({"ok": all_ok, "outcomes": out}, ensure_ascii=False, indent=2))
                else:
                    for item in out:
                        print(f"[{item['status']}] {item['tier_used']} -> {item['detail']}")
                return 0 if all_ok else 1

            if args.goal:
                res = asyncio.run(
                    orch.run_goal(
                        args.goal,
                        max_steps=args.max_steps,
                        mode=args.mode,
                        preflight_triage=not bool(args.no_triage),
                        max_workers=args.max_workers,
                    )
                )
                if args.json:
                    print(json.dumps(res, ensure_ascii=False, indent=2))
                else:
                    state_tag = "DONE" if res.get("ok") else "STOPPED"
                    print(f"[{state_tag}] {res.get('summary', '')}")
                return 0 if res.get("ok") else 1

            try:
                return asyncio.run(
                    _run_interactive_live(
                        orch,
                        audio_backend=args.audio_backend,
                        no_audio=args.no_audio,
                        half_duplex=args.half_duplex,
                        ptt=args.ptt,
                        delta_hz=args.delta_hz,
                    )
                )
            except KeyboardInterrupt:
                return 0
        finally:
            close_fn = getattr(driver, "close", None)
            if callable(close_fn):
                close_fn()

    if args.subcommand == "triage":
        cfg = load_config()
        if args.decider:
            cfg.models.decider_model = args.decider
        driver = create_os_driver(args.platform)
        orch = SkyGravityOrchestrator(config=cfg, driver=driver)
        try:
            triage_res = asyncio.run(
                orch.triage_task(
                    args.goal,
                    urls=list(args.urls or ()),
                    subtasks=list(args.subtasks or ()),
                    max_workers=args.max_workers,
                    min_confidence=args.min_confidence,
                    include_tabs=(args.platform != "mock"),
                    include_frame=False,
                    context=args.context,
                    respect_intuition=not bool(args.force_decider),
                    solo_threshold_s=args.solo_threshold,
                    elapsed_s=args.elapsed,
                    steps_taken=args.steps_taken,
                    discovered_items=args.discovered_items,
                )
            )
            payload = triage_res.to_wire_dict()
            payload["ok"] = True
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                int_dec = triage_res.intuition.get("decision", "")
                est_s = triage_res.intuition.get("estimated_solo_seconds", 0.0)
                print(
                    f"Intuition: {int_dec} (~{est_s:.0f}s) | Mode: {triage_res.execution_mode} | "
                    f"Agents: {triage_res.recommended_agents}/{triage_res.max_workers} | "
                    f"Confidence: {triage_res.confidence:.2f} | SideEffects: {triage_res.side_effect_policy} | "
                    f"SkippedDecider: {triage_res.skipped_decider} | Via: {triage_res.via}"
                )
                if triage_res.rationale:
                    print(f"Rationale: {triage_res.rationale}")
            return 0
        finally:
            close_fn = getattr(driver, "close", None)
            if callable(close_fn):
                close_fn()

    if args.subcommand == "profiles":
        cfg = load_config()
        cache_path = (args.cache_path or "").strip() or (cfg.page_cache_path or None)
        store = PageProfileStore(path=cache_path, enabled=cfg.enable_page_cache)
        target_key = (args.key or args.page_key or "").strip()

        if args.action == "list":
            items = store.list_profiles()
            if args.json:
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "enabled": store.enabled,
                            "path": str(store.path),
                            "count": len(items),
                            "profiles": items,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(f"SkyGravity Page Profiles ({len(items)}) — {store.path}")
                for item in items:
                    print(
                        f"  - {item['page_key']} | mode={item['preferred_mode'] or 'auto'} "
                        f"| anchors={item['anchor_count']} | visits={item['visit_count']}"
                    )
            return 0

        if args.action == "inspect":
            if not target_key:
                err_payload = {"ok": False, "error": "page_key is required for inspect"}
                if args.json:
                    print(json.dumps(err_payload, ensure_ascii=False, indent=2))
                else:
                    print("Error: page_key is required for inspect", file=sys.stderr)
                return 2
            prof = store.get(target_key)
            if prof is None:
                err_payload = {"ok": False, "error": f"Profile not found: {target_key}"}
                if args.json:
                    print(json.dumps(err_payload, ensure_ascii=False, indent=2))
                else:
                    print(f"Profile not found: {target_key}", file=sys.stderr)
                return 1
            if args.json:
                print(
                    json.dumps(
                        {"ok": True, "profile": prof.to_dict()},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(json.dumps(prof.to_dict(), ensure_ascii=False, indent=2))
            return 0

        if args.action == "clear":
            if target_key:
                deleted = store.delete(target_key)
                if args.json:
                    print(
                        json.dumps(
                            {
                                "ok": True,
                                "deleted": deleted,
                                "page_key": target_key,
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                else:
                    print(f"{'Deleted' if deleted else 'Not found'}: {target_key}")
                return 0
            cleared = store.clear()
            if args.json:
                print(
                    json.dumps(
                        {"ok": True, "cleared": cleared},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(f"Cleared {cleared} cached page profile(s).")
            return 0

    if args.subcommand == "board":
        if args.board_cmd == "serve":
            srv = LiveBoardServer(
                host=args.host,
                port=args.port,
                backend=args.backend,
                allow_non_loopback=bool(args.allow_non_loopback),
            )
            def _handle_sig(_signum: int, _frame: Any) -> None:
                import threading

                threading.Thread(target=srv.shutdown, daemon=True).start()

            for sig_name in ("SIGTERM", "SIGINT"):
                sig_val = getattr(signal, sig_name, None)
                if sig_val is not None:
                    try:
                        signal.signal(sig_val, _handle_sig)
                    except (OSError, ValueError):
                        pass
            print(f"SkyGravity 6-Pane Live Board listening on {srv.url}", flush=True)
            srv.serve_forever()
            return 0

        if args.board_cmd == "ctl":
            ctl = args.ctl_cmd
            try:
                res = run_board_ctl(
                    args.base_url,
                    ctl,
                    query=getattr(args, "query", ""),
                    layout=getattr(args, "layout", "auto"),
                    no_reset=bool(getattr(args, "no_reset", False)),
                    phase=getattr(args, "phase", ""),
                    phase_label=getattr(args, "label", "") if ctl == "phase" else "",
                    slot=getattr(args, "slot", None),
                    url=getattr(args, "url", ""),
                    focus_text=(getattr(args, "focus", "") if ctl == "browse" else getattr(args, "text", "")),
                    scroll_y=getattr(args, "scroll_y", None),
                    thought_line=getattr(args, "say", ""),
                    loading_thought=getattr(args, "loading_say", ""),
                    label=getattr(args, "label", "") if ctl != "phase" else "",
                    site_label=getattr(args, "site_label", ""),
                    status=getattr(args, "status", None),
                    wait_s=float(getattr(args, "wait", 0.8)),
                    x=getattr(args, "x", None),
                    y=getattr(args, "y", None),
                    click=bool(getattr(args, "click", False)),
                    heading=getattr(args, "heading", ""),
                    card_tag=getattr(args, "card_tag", ""),
                    card_color=getattr(args, "card_color", ""),
                    card_text=getattr(args, "card_text", ""),
                    table_json=getattr(args, "table_json", ""),
                    hint=getattr(args, "hint", None),
                    confirm_label=getattr(args, "confirm_label", ""),
                    confirm_state=getattr(args, "confirm_state", ""),
                    clear_cards=bool(getattr(args, "clear", False)),
                    display_json=getattr(args, "display", ""),
                    region=getattr(args, "region", "right_half"),
                    count=int(getattr(args, "count", 6)),
                    content_inset_top=float(getattr(args, "content_inset_top", 0.0)),
                    rects_json=getattr(args, "rects_json", ""),
                    clear_tiles=bool(getattr(args, "clear", False)) if ctl == "tiles" else False,
                    text=getattr(args, "text", "") if ctl == "prompt" else "",
                    source=getattr(args, "source", "cli"),
                    platform=getattr(args, "platform", "macos"),
                    since_seq=int(getattr(args, "since_seq", 0)),
                    reason=getattr(args, "reason", "cli_stop"),
                    step_delay_s=float(getattr(args, "step_delay", 0.35)),
                )
            except Exception as exc:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
                return 1
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
