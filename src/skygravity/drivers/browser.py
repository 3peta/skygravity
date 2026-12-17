"""VM-optimized managed headless Chromium/CDP OSDriver for concurrent multi-tab automation."""

from __future__ import annotations

import atexit
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from typing import Any, Callable, Mapping, Sequence

from PIL import Image

from skygravity.core.contracts import (
    BBoxPx,
    BrowserTab,
    Command,
    Frame,
    RawAXNode,
    SceneNode,
)
from ._utils import compute_dhash, encode_jpeg
from .cdp_bridge import CDPBrowserBridge, CDPNodeHandle
from .proxy import (
    LocalAuthProxyForwarder,
    ProxyConfig,
    resolve_proxy_config,
    strip_proxy_env,
)

_CHROME_BINARY_CANDIDATES: tuple[str, ...] = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "brave-browser",
    "microsoft-edge",
)

_MACOS_CHROME_PATHS: tuple[str, ...] = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
)

_WINDOWS_CHROME_PATHS: tuple[str, ...] = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
)


def find_chromium_executable(
    env: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> str | None:
    """Locate an installed Chromium-based browser executable suitable for CDP headless mode."""
    environ = os.environ if env is None else env
    which = which_fn or shutil.which

    override = str(environ.get("SKYGRAVITY_CHROME_PATH") or "").strip()
    if override:
        if os.path.isfile(override) and os.access(override, os.X_OK):
            return override
        found = which(override)
        if found:
            return found

    for name in _CHROME_BINARY_CANDIDATES:
        found = which(name)
        if found:
            return found

    if sys.platform == "darwin":
        for path in _MACOS_CHROME_PATHS:
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path
    elif sys.platform == "win32":
        for path in _WINDOWS_CHROME_PATHS:
            if os.path.isfile(path):
                return path

    return None


def _allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _cleanup_driver_ref(ref: weakref.ReferenceType[CDPBrowserDriver]) -> None:
    drv = ref()
    if drv is not None:
        try:
            drv.close()
        except Exception:
            pass


class CDPBrowserDriver:
    """First-class headless/managed Chromium OSDriver tuned for Linux VMs and concurrent multi-tab workloads."""

    platform_name: str = "browser"

    def __init__(
        self,
        endpoint_url: str | None = None,
        *,
        auto_launch: bool = True,
        headless: bool = True,
        width: int = 1280,
        height: int = 800,
        initial_url: str = "about:blank",
        user_data_dir: str | None = None,
        chrome_path: str | None = None,
        extra_args: Sequence[str] = (),
        startup_timeout_s: float = 10.0,
        max_tabs: int = 20,
        enable_page_events: bool = True,
        auto_handle_dialogs: bool = True,
        trusted_click: bool = True,
        proxy_url: str | None = None,
        proxy_username: str | None = None,
        proxy_password: str | None = None,
        no_proxy: str | Sequence[str] | None = None,
        proxy_loopback: bool | None = None,
        env: Mapping[str, str] | None = None,
        cdp_bridge: CDPBrowserBridge | None = None,
    ) -> None:
        self._env = dict(os.environ if env is None else env)
        self.width = max(320, int(width))
        self.height = max(240, int(height))
        self.headless = bool(headless)
        self.auto_launch = bool(auto_launch)
        self.initial_url = (initial_url or "about:blank").strip() or "about:blank"
        self._explicit_user_data_dir = (user_data_dir or "").strip() or None
        self._chrome_path = (chrome_path or "").strip() or None
        self._extra_args = tuple(str(a) for a in extra_args if str(a).strip())
        self.startup_timeout_s = max(1.0, float(startup_timeout_s))
        self.max_tabs = max(1, int(max_tabs))
        self.enable_page_events = bool(enable_page_events)
        self.auto_handle_dialogs = bool(auto_handle_dialogs)
        self.trusted_click = bool(trusted_click)
        self._proxy_config: ProxyConfig | None = resolve_proxy_config(
            proxy_url=proxy_url,
            proxy_username=proxy_username,
            proxy_password=proxy_password,
            no_proxy=no_proxy,
            proxy_loopback=proxy_loopback,
            env=self._env,
        )
        self._proxy_forwarder: LocalAuthProxyForwarder | None = None

        self._lock = threading.RLock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._temp_profile_dir: tempfile.TemporaryDirectory[str] | None = None
        self._owns_browser = False
        self._closing = False
        self._close_gen = 0
        self._frame_seq = 0
        self._kill_latched = False

        if cdp_bridge is not None:
            self._cdp: CDPBrowserBridge = cdp_bridge
            self._explicit_endpoint = True
        else:
            raw_ep = (endpoint_url if endpoint_url is not None else self._env.get("SKYGRAVITY_CDP_URL", "")).strip()
            if raw_ep:
                self._cdp = CDPBrowserBridge(
                    endpoint_url=raw_ep,
                    env=self._env,
                    timeout_s=0.5,
                    backoff_s=0.5,
                    max_tabs=self.max_tabs,
                    enable_page_events=self.enable_page_events,
                    auto_handle_dialogs=self.auto_handle_dialogs,
                    trusted_click=self.trusted_click,
                )
                self._explicit_endpoint = True
            else:
                self._cdp = CDPBrowserBridge(
                    endpoint_url="",
                    env=self._env,
                    timeout_s=0.5,
                    backoff_s=0.5,
                    max_tabs=self.max_tabs,
                    enable_page_events=self.enable_page_events,
                    auto_handle_dialogs=self.auto_handle_dialogs,
                    trusted_click=self.trusted_click,
                )
                self._explicit_endpoint = False

        atexit.register(_cleanup_driver_ref, weakref.ref(self))

    @property
    def cdp(self) -> CDPBrowserBridge:
        return self._cdp

    @property
    def endpoint_url(self) -> str:
        return self._cdp.endpoint_url

    @property
    def proxy_config(self) -> ProxyConfig | None:
        return self._proxy_config

    def proxy_info(self) -> dict[str, Any]:
        """Return redacted proxy status (never includes credentials)."""
        if self._proxy_config is None:
            return {"configured": False}
        info = self._proxy_config.to_public_dict()
        info["forwarder_running"] = bool(self._proxy_forwarder is not None and self._proxy_forwarder.is_running)
        return info

    @property
    def is_running(self) -> bool:
        if self._closing:
            return False
        if self._proc is not None and self._proc.poll() is None:
            return True
        if self._cdp.enabled:
            ok, _, _ = self._cdp.probe(force=False)
            return ok
        return False

    def build_launch_args(
        self,
        executable: str,
        port: int,
        profile_dir: str,
        *,
        proxy_server: str | None = None,
        proxy_bypass_list: str | None = None,
    ) -> list[str]:
        """Build Chromium CLI flags optimized for Linux VMs and concurrent background tabs (no proxy secrets)."""
        args = [
            executable,
            f"--remote-debugging-port={int(port)}",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={profile_dir}",
            f"--window-size={self.width},{self.height}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-features=CalculateNativeWinOcclusion,TranslateUI",
            "--mute-audio",
        ]
        if proxy_server:
            args.append(f"--proxy-server={proxy_server}")
            if proxy_bypass_list:
                args.append(f"--proxy-bypass-list={proxy_bypass_list}")
        if self.headless:
            args.append("--headless=new")
        if sys.platform.startswith("linux"):
            args.extend(["--no-sandbox", "--disable-setuid-sandbox"])
        args.extend(self._extra_args)
        args.append(self.initial_url)
        return args

    def _stop_proxy_forwarder(self) -> None:
        fwd = self._proxy_forwarder
        self._proxy_forwarder = None
        if fwd is not None:
            try:
                fwd.stop()
            except Exception:
                pass

    def _cleanup_failed_launch_locked(self) -> None:
        """Clean up a failed Chrome launch attempt without setting _closing=True."""
        self._cdp.close()
        proc = self._proc
        self._proc = None
        owns = self._owns_browser
        self._owns_browser = False
        if owns and proc is not None:
            self._terminate_process_tree(proc)
            if proc.stderr is not None:
                try:
                    proc.stderr.close()
                except Exception:
                    pass
        self._stop_proxy_forwarder()
        self._cleanup_temp_profile()

    def start(self) -> tuple[bool, str]:
        """Ensure a CDP-enabled Chromium browser is reachable (launching headless Chrome if needed)."""
        with self._lock:
            self._closing = False
            launch_gen = self._close_gen

            if self._cdp.enabled:
                ok, detail, _ = self._cdp.probe(force=True)
                if ok:
                    return (True, detail)
                if self._explicit_endpoint and not self.auto_launch:
                    return (False, detail)

            if not self.auto_launch:
                return (False, "CDP endpoint unavailable and auto_launch=False")

            if self._proc is not None and self._proc.poll() is None and self._cdp.enabled:
                ok, detail, _ = self._cdp.probe(force=True)
                if ok:
                    return (True, detail)

            exe = self._chrome_path or find_chromium_executable(env=self._env)
            if not exe:
                return (
                    False,
                    "No Chromium/Google Chrome executable found (set SKYGRAVITY_CHROME_PATH or install google-chrome/chromium)",
                )

            last_err = "Timed out waiting for Chromium CDP endpoint"
            for launch_attempt in range(2):
                if self._closing or self._close_gen != launch_gen:
                    self._cleanup_failed_launch_locked()
                    return (False, "Chromium launch aborted: driver is closing")

                port = _allocate_loopback_port()
                if self._explicit_user_data_dir:
                    os.makedirs(self._explicit_user_data_dir, exist_ok=True)
                    profile_dir = self._explicit_user_data_dir
                else:
                    self._temp_profile_dir = tempfile.TemporaryDirectory(prefix="skygravity_chrome_")
                    profile_dir = self._temp_profile_dir.name

                proxy_server_arg: str | None = None
                proxy_bypass_arg: str | None = None
                child_env = strip_proxy_env(self._env)
                if self._proxy_config is not None:
                    proxy_bypass_arg = self._proxy_config.chrome_bypass_list()
                    if self._proxy_config.needs_local_forwarder:
                        self._stop_proxy_forwarder()
                        fwd = LocalAuthProxyForwarder(self._proxy_config)
                        proxy_server_arg = fwd.start()
                        self._proxy_forwarder = fwd
                    else:
                        proxy_server_arg = self._proxy_config.safe_url()

                cmd = self.build_launch_args(
                    exe,
                    port,
                    profile_dir,
                    proxy_server=proxy_server_arg,
                    proxy_bypass_list=proxy_bypass_arg,
                )
                stderr_log_path = os.path.join(profile_dir, "skygravity_chrome_stderr.log")
                stderr_file: Any = None
                try:
                    if self._closing or self._close_gen != launch_gen:
                        self._cleanup_failed_launch_locked()
                        return (False, "Chromium launch aborted: driver is closing")
                    stderr_file = open(stderr_log_path, "wb")
                    popen_kwargs: dict[str, Any] = {
                        "stdin": subprocess.DEVNULL,
                        "stdout": subprocess.DEVNULL,
                        "stderr": stderr_file,
                        "env": child_env,
                        "start_new_session": (sys.platform != "win32"),
                    }
                    if sys.platform == "win32":
                        popen_kwargs["creationflags"] = (
                            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
                        )
                    self._proc = subprocess.Popen(cmd, **popen_kwargs)
                except Exception as exc:
                    if stderr_file is not None:
                        try:
                            stderr_file.close()
                        except Exception:
                            pass
                    self._cleanup_failed_launch_locked()
                    return (False, f"Failed to launch Chromium ({exe}): {exc}")
                finally:
                    if stderr_file is not None:
                        try:
                            stderr_file.close()
                        except Exception:
                            pass

                self._owns_browser = True
                self._cdp.close()
                self._cdp = CDPBrowserBridge(
                    endpoint_url=f"http://127.0.0.1:{port}",
                    env=self._env,
                    timeout_s=0.5,
                    backoff_s=0.2,
                    target_cache_ttl_s=0.25,
                    max_tabs=self.max_tabs,
                    enable_page_events=self.enable_page_events,
                    auto_handle_dialogs=self.auto_handle_dialogs,
                    trusted_click=self.trusted_click,
                )

                deadline = time.monotonic() + self.startup_timeout_s
                last_detail = "Timed out waiting for Chromium CDP endpoint"
                early_exit = False
                while time.monotonic() < deadline:
                    if self._closing or self._close_gen != launch_gen:
                        self._cleanup_failed_launch_locked()
                        return (False, "Chromium launch aborted: driver closed")
                    if self._proc.poll() is not None:
                        rc = self._proc.returncode
                        stderr_snippet = ""
                        try:
                            with open(stderr_log_path, "rb") as sf:
                                stderr_snippet = sf.read(4096).decode("utf-8", errors="replace").strip()[:400]
                        except Exception:
                            stderr_snippet = ""
                        last_err = f"Chromium exited early (code={rc}): {stderr_snippet}"
                        self._cleanup_failed_launch_locked()
                        early_exit = True
                        break
                    ok, detail, pages = self._cdp.probe(force=True)
                    if ok and pages:
                        tabs = self._cdp.list_tabs(force=False)
                        if tabs:
                            self._cdp.active_tab_id = tabs[0].tab_id
                        return (True, detail)
                    last_detail = detail
                    time.sleep(0.08)

                if early_exit:
                    if launch_attempt == 0:
                        continue
                    return (False, last_err)

                self._cleanup_failed_launch_locked()
                return (False, last_detail)

            return (False, last_err)

    def ensure_started(self) -> bool:
        if self._closing:
            return False
        if self._cdp.enabled:
            ok, _, _ = self._cdp.probe(force=False)
            if ok:
                return True
        ok, _ = self.start()
        return ok

    def _cleanup_temp_profile(self) -> None:
        if self._temp_profile_dir is not None:
            try:
                self._temp_profile_dir.cleanup()
            except Exception:
                pass
            self._temp_profile_dir = None

    @staticmethod
    def _terminate_process_tree(proc: subprocess.Popen[bytes]) -> None:
        """Terminate managed Chromium and all child processes (zygotes, renderers, crashpad)."""
        pid = int(proc.pid)
        if sys.platform != "win32":
            # start_new_session=True places Chromium in its own process group (pgid == pid).
            if proc.poll() is None:
                try:
                    os.killpg(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    pass
                except Exception:
                    pass
            # Always sweep any remaining child processes in the process group with SIGKILL.
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except Exception:
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            if proc.poll() is None:
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
            return

        # Windows: run taskkill /F /T /PID first while parent-child links are intact so all Chromium
        # child processes (renderers, GPU, crashpad) are reaped together, then ensure parent exit.
        if proc.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5.0,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                pass
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                pass
            except Exception:
                pass
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass

    def close(self) -> None:
        """Close pooled WebSockets and terminate the managed Chromium process group if owned."""
        self._close_gen += 1
        self._closing = True
        with self._lock:
            self._cleanup_failed_launch_locked()

    def __enter__(self) -> CDPBrowserDriver:
        ok, detail = self.start()
        if not ok:
            raise RuntimeError(detail)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # --- Multi-tab convenience API ---

    def list_tabs(self, *, force: bool = False) -> list[BrowserTab]:
        if not self.ensure_started():
            return []
        return self._cdp.list_tabs(force=force)

    def new_tab(self, url: str = "about:blank", *, background: bool = False) -> tuple[bool, BrowserTab | None, str]:
        if not self.ensure_started():
            return (False, None, "Browser failed to start")
        return self._cdp.new_tab(url=url, background=background)

    def switch_tab(self, tab_ref: str | int) -> tuple[bool, BrowserTab | None, str]:
        if not self.ensure_started():
            return (False, None, "Browser failed to start")
        return self._cdp.activate_tab(tab_ref)

    def close_tab(self, tab_ref: str | int | None = None) -> tuple[bool, str, str]:
        if not self.ensure_started():
            return (False, "", "Browser failed to start")
        return self._cdp.close_tab(tab_ref)

    # --- OSDriver protocol ---

    def get_screen_size(self) -> tuple[int, int]:
        return (self.width, self.height)

    def get_active_window(self, *, tab_id: str | None = None) -> dict[str, Any]:
        if not self.ensure_started():
            return {
                "app_name": "chromium",
                "window_title": "",
                "window_id": "",
                "pid": self._proc.pid if self._proc is not None else 0,
                "bbox": BBoxPx(0, 0, self.width, self.height),
            }
        tab = self._cdp.resolve_tab(tab_id)
        return {
            "app_name": "chromium",
            "window_title": tab.title if tab is not None else "",
            "window_id": tab.tab_id if tab is not None else "",
            "tab_id": tab.tab_id if tab is not None else "",
            "page_url": tab.url if tab is not None else "",
            "pid": self._proc.pid if self._proc is not None else 0,
            "bbox": BBoxPx(0, 0, self.width, self.height),
        }

    def read_ax_tree(
        self,
        exclude_apps: Sequence[str] = (),
        max_nodes: int = 250,
        *,
        tab_id: str | None = None,
    ) -> list[RawAXNode]:
        _ = exclude_apps
        if not self.ensure_started():
            return []
        active = self.get_active_window(tab_id=tab_id)
        return self._cdp.read_dom_nodes(active_window=active, max_nodes=max_nodes, tab_id=tab_id)

    def capture_frame(
        self,
        region: BBoxPx | None = None,
        exclude_apps: Sequence[str] = (),
        *,
        tab_id: str | None = None,
    ) -> Frame:
        _ = exclude_apps
        if self.ensure_started():
            shot = self._cdp.capture_tab_screenshot(tab_id=tab_id, region=region)
            if shot is not None:
                return shot
        self._frame_seq += 1
        w = region.w if region is not None else self.width
        h = region.h if region is not None else self.height
        img = Image.new("RGB", (max(1, w), max(1, h)), (0, 0, 0))
        crop_box = BBoxPx(region.x, region.y, img.width, img.height) if region is not None else None
        return Frame(
            jpeg_bytes=encode_jpeg(img),
            width=img.width,
            height=img.height,
            timestamp=time.monotonic(),
            seq=self._frame_seq,
            dhash=compute_dhash(img),
            crop_box=crop_box,
        )

    def act_background(self, node: SceneNode, command: Command) -> tuple[bool, str]:
        if not self.ensure_started():
            return (False, "Browser failed to start")
        if isinstance(node.native_handle, CDPNodeHandle):
            return self._cdp.act_node(node, command)
        return (False, "Node does not carry a CDPNodeHandle")

    def act_drive(self, command: Command, *, tab_id: str | None = None) -> tuple[bool, str]:
        if not self.ensure_started():
            return (False, "Browser failed to start")
        verb = command.verb
        if verb == "navigate":
            return self._cdp.navigate(command.text or "", tab_id=tab_id)
        if verb == "scroll":
            return self._cdp.scroll_tab(command.dx, command.dy, tab_id=tab_id)
        if verb == "press":
            return self._cdp.dispatch_key_event(command.keys, tab_id=tab_id)
        if verb == "type":
            return self._cdp.insert_text(command.text or "", tab_id=tab_id)
        if verb == "new_tab":
            ok, _tab, msg = self._cdp.new_tab(
                url=command.text or "about:blank",
                background=bool(command.meta.get("background", False)),
            )
            return (ok, msg)
        if verb == "switch_tab":
            ok, _tab, msg = self._cdp.activate_tab(command.text or command.target_query or "")
            return (ok, msg)
        if verb == "close_tab":
            ok, _closed, msg = self._cdp.close_tab(command.text or command.target_query or tab_id)
            return (ok, msg)
        if verb == "open_app":
            target = (command.text or "").strip()
            if target.lower().startswith(("http://", "https://")):
                ok, _tab, msg = self._cdp.new_tab(url=target, background=False)
                return (ok, msg)
            return (False, f"Browser driver only supports HTTP(S) URLs for open_app, got {target!r}")
        if verb in {"click", "double", "focus"} and command.x is not None and command.y is not None:
            # Synthesize CDP mouse event at viewport coordinates for visual/canvas nodes
            tab = self._cdp.resolve_tab(tab_id)
            if tab is None or not tab.ws_url:
                return (False, "No matching CDP tab for pointer event")
            clicks = 2 if verb == "double" else 1
            try:
                self._cdp._call_cdp(
                    tab.ws_url,
                    "Input.dispatchMouseEvent",
                    {"type": "mouseMoved", "x": int(command.x), "y": int(command.y)},
                )
                for c in range(1, clicks + 1):
                    self._cdp._call_cdp(
                        tab.ws_url,
                        "Input.dispatchMouseEvent",
                        {
                            "type": "mousePressed",
                            "x": int(command.x),
                            "y": int(command.y),
                            "button": "left",
                            "clickCount": c,
                        },
                    )
                    self._cdp._call_cdp(
                        tab.ws_url,
                        "Input.dispatchMouseEvent",
                        {
                            "type": "mouseReleased",
                            "x": int(command.x),
                            "y": int(command.y),
                            "button": "left",
                            "clickCount": c,
                        },
                    )
                return (True, f"cdp_mouse_{verb} ({command.x}, {command.y})")
            except Exception as exc:
                return (False, f"cdp mouse error: {exc}")
        return (False, f"Unsupported browser drive verb: {verb!r}")

    def release_all_inputs(self) -> None:
        return None

    def poll_physical_takeover(self) -> bool:
        return False

    def poll_kill_switch(self) -> bool:
        if self._kill_latched:
            self._kill_latched = False
            return True
        return False
