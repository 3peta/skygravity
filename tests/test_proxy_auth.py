"""Tests for authenticated HTTP/HTTPS/SOCKS5 proxy support and credential-free Chromium launch."""

from __future__ import annotations

import asyncio
import base64
import http.server
import json
import os
import socket
import struct
import sys
import threading
import unittest
import urllib.request
from typing import Any

from skygravity.cli import run_doctor
from skygravity.config import SkyGravityConfig
from skygravity.core.contracts import ActionMode
from skygravity.drivers.browser import CDPBrowserDriver, find_chromium_executable
from skygravity.drivers.proxy import (
    LocalAuthProxyForwarder,
    host_matches_no_proxy,
    resolve_proxy_config,
    strip_proxy_env,
)
from skygravity.providers.decider import OfflineHeuristicDecider
from skygravity.runtime.orchestrator import SkyGravityOrchestrator


class _StrictAuthUpstreamHTTPProxy:
    """Minimal strict HTTP + CONNECT proxy requiring exact Proxy-Authorization Basic credentials."""

    def __init__(self, expected_user: str, expected_pass: str) -> None:
        raw = f"{expected_user}:{expected_pass}".encode("utf-8")
        self.expected_auth = "Basic " + base64.b64encode(raw).decode("ascii")
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(32)
        self._srv.settimeout(0.2)
        self.port = int(self._srv.getsockname()[1])
        self._stop = threading.Event()
        self.seen_requests: list[tuple[str, str, bool]] = []
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        self._thread.join(timeout=1.5)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                cli, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(cli,), daemon=True).start()

    @staticmethod
    def _relay(src: socket.socket, dst: socket.socket) -> None:
        try:
            while True:
                data = src.recv(8192)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def _handle(self, cli: socket.socket) -> None:
        up: socket.socket | None = None
        try:
            cli.settimeout(5.0)
            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                chunk = cli.recv(4096)
                if not chunk:
                    return
                buf.extend(chunk)
            idx = buf.index(b"\r\n\r\n")
            head = bytes(buf[:idx]).decode("latin-1")
            rest = bytes(buf[idx + 4 :])
            lines = head.split("\r\n")
            method, target, version = lines[0].split(" ", 2)
            auth_val = ""
            for h in lines[1:]:
                if ":" in h:
                    k, v = h.split(":", 1)
                    if k.strip().lower() == "proxy-authorization":
                        auth_val = v.strip()
            authed = auth_val == self.expected_auth
            self.seen_requests.append((method, target, authed))
            if not authed:
                cli.sendall(
                    b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                    b'Proxy-Authenticate: Basic realm="StrictTestProxy"\r\n'
                    b"Content-Length: 13\r\nConnection: close\r\n\r\n407 Auth Fail"
                )
                return

            if method.upper() == "CONNECT":
                host, port_s = target.rsplit(":", 1)
                up = socket.create_connection((host, int(port_s)), timeout=5.0)
                cli.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if rest:
                    up.sendall(rest)
                cli.settimeout(None)
                up.settimeout(None)
                t = threading.Thread(target=self._relay, args=(cli, up), daemon=True)
                t.start()
                self._relay(up, cli)
                t.join(timeout=1.5)
                return

            # Plain HTTP proxy forward
            import urllib.parse

            parsed = urllib.parse.urlsplit(target)
            host = parsed.hostname or "127.0.0.1"
            port = int(parsed.port or 80)
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"
            up = socket.create_connection((host, port), timeout=5.0)
            fwd_lines = [f"{method} {path} {version}"]
            for h in lines[1:]:
                if ":" not in h:
                    continue
                k, _ = h.split(":", 1)
                if k.strip().lower() in {"proxy-authorization", "proxy-connection"}:
                    continue
                fwd_lines.append(h)
            up.sendall(("\r\n".join(fwd_lines) + "\r\n\r\n").encode("latin-1") + rest)
            cli.settimeout(None)
            up.settimeout(None)
            t = threading.Thread(target=self._relay, args=(cli, up), daemon=True)
            t.start()
            self._relay(up, cli)
            t.join(timeout=1.5)
        except OSError:
            pass
        finally:
            if up is not None:
                try:
                    up.close()
                except OSError:
                    pass
            try:
                cli.close()
            except OSError:
                pass


class _StrictAuthSOCKS5Proxy:
    """Minimal RFC 1928 + RFC 1929 SOCKS5 proxy requiring username/password authentication."""

    def __init__(self, expected_user: str, expected_pass: str) -> None:
        self.expected_user = expected_user
        self.expected_pass = expected_pass
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(16)
        self._srv.settimeout(0.2)
        self.port = int(self._srv.getsockname()[1])
        self._stop = threading.Event()
        self.authed_connections = 0
        self.seen_requests: list[tuple[int, str, int]] = []
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        self._thread.join(timeout=1.5)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                cli, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(cli,), daemon=True).start()

    @staticmethod
    def _recv_exact(sock: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise EOFError
            buf.extend(chunk)
        return bytes(buf)

    def _handle(self, cli: socket.socket) -> None:
        up: socket.socket | None = None
        try:
            cli.settimeout(5.0)
            ver, nmethods = self._recv_exact(cli, 2)
            methods = self._recv_exact(cli, nmethods)
            require_auth = bool(self.expected_user or self.expected_pass)
            if ver != 5:
                cli.sendall(b"\x05\xff")
                return
            if require_auth:
                if 2 not in methods:
                    cli.sendall(b"\x05\xff")
                    return
                cli.sendall(b"\x05\x02")
                aver, ulen = self._recv_exact(cli, 2)
                user = self._recv_exact(cli, ulen).decode("utf-8")
                plen = self._recv_exact(cli, 1)[0]
                pw = self._recv_exact(cli, plen).decode("utf-8")
                if aver != 1 or user != self.expected_user or pw != self.expected_pass:
                    cli.sendall(b"\x01\x01")
                    return
                cli.sendall(b"\x01\x00")
                self.authed_connections += 1
            else:
                if 0 not in methods:
                    cli.sendall(b"\x05\xff")
                    return
                cli.sendall(b"\x05\x00")

            req = self._recv_exact(cli, 4)
            atyp = req[3]
            if atyp == 1:
                host = socket.inet_ntoa(self._recv_exact(cli, 4))
            elif atyp == 3:
                alen = self._recv_exact(cli, 1)[0]
                host = self._recv_exact(cli, alen).decode("ascii")
            elif atyp == 4:
                host = socket.inet_ntop(socket.AF_INET6, self._recv_exact(cli, 16))
            else:
                cli.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            port = struct.unpack("!H", self._recv_exact(cli, 2))[0]
            self.seen_requests.append((atyp, host, port))
            dial_host = "127.0.0.1" if host == "localhost" else host
            up = socket.create_connection((dial_host, port), timeout=5.0)
            cli.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
            cli.settimeout(None)
            up.settimeout(None)
            t = threading.Thread(target=_StrictAuthUpstreamHTTPProxy._relay, args=(cli, up), daemon=True)
            t.start()
            _StrictAuthUpstreamHTTPProxy._relay(up, cli)
            t.join(timeout=1.5)
        except Exception:
            pass
        finally:
            if up is not None:
                try:
                    up.close()
                except OSError:
                    pass
            try:
                cli.close()
            except OSError:
                pass


class _ProxyTargetHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        html = (
            "<!doctype html><html><head><title>Proxied Page OK</title></head>"
            "<body><h1>Through Auth Proxy</h1>"
            '<button id="go" type="button" onclick="document.title=\'Proxied Clicked\'">Click Proxy Button</button>'
            "</body></html>"
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or "0")
        body = self.rfile.read(length) if length > 0 else b""
        resp = b"ECHO:" + body
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)

    def log_message(self, format: str, *args: Any) -> None:
        return


class ProxyAuthUnitTests(unittest.TestCase):
    def test_resolve_proxy_config_priority_decoding_redaction_and_validation(self) -> None:
        env = {
            "HTTP_PROXY": "http://fallback:pw@http.internal:8080",
            "HTTPS_PROXY": "http://muse%40corp:s3cr%40t%3Apw@proxy.internal:3128",
            "NO_PROXY": ".corp.local,10.0.0.0/8",
        }
        cfg = resolve_proxy_config(env=env)
        assert cfg is not None
        self.assertEqual(cfg.scheme, "http")
        self.assertEqual(cfg.host, "proxy.internal")
        self.assertEqual(cfg.port, 3128)
        self.assertEqual(cfg.username, "muse@corp")
        self.assertEqual(cfg.password, "s3cr@t:pw")
        self.assertTrue(cfg.has_auth)
        self.assertTrue(cfg.needs_local_forwarder)

        # Redaction invariants
        for redacted in (cfg.safe_url(), repr(cfg), json.dumps(cfg.to_public_dict())):
            self.assertNotIn("muse@corp", redacted)
            self.assertNotIn("s3cr@t", redacted)
            self.assertNotIn("s3cr%40t", redacted)

        # SKYGRAVITY_PROXY_URL takes priority over HTTPS_PROXY
        cfg2 = resolve_proxy_config(
            env={**env, "SKYGRAVITY_PROXY_URL": "socks5h://u1:p1@socks.internal:1080"},
        )
        assert cfg2 is not None
        self.assertEqual(cfg2.scheme, "socks5h")
        self.assertEqual(cfg2.host, "socks.internal")

        # NO_PROXY matching and bypass list
        self.assertTrue(host_matches_no_proxy("api.corp.local", cfg.no_proxy))
        self.assertTrue(host_matches_no_proxy("10.12.34.56", cfg.no_proxy))
        self.assertFalse(host_matches_no_proxy("example.com", cfg.no_proxy))
        bypass = cfg.chrome_bypass_list()
        self.assertIn("127.0.0.1", bypass)
        self.assertIn("localhost", bypass)
        self.assertIn(".corp.local", bypass)

        # strip_proxy_env strips all proxy secrets
        scrubbed = strip_proxy_env({**env, "SKYGRAVITY_PROXY_PASSWORD": "SECRET", "PATH": "/usr/bin"})
        self.assertEqual(scrubbed, {"PATH": "/usr/bin"})

        # Validation rejects CRLF injection and unsupported schemes
        with self.assertRaises(ValueError):
            resolve_proxy_config(proxy_url="http://u:p@proxy.internal:8080\r\nInjected: 1")
        with self.assertRaises(ValueError):
            resolve_proxy_config(proxy_url="ftp://proxy.internal:21")

    def test_local_auth_proxy_forwarder_http_connect_and_socks5_auth(self) -> None:
        target = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ProxyTargetHandler)
        target_port = target.server_address[1]
        t_thr = threading.Thread(target=target.serve_forever, daemon=True)
        t_thr.start()
        self.addCleanup(target.shutdown)
        self.addCleanup(target.server_close)

        # 1. Strict HTTP + CONNECT upstream proxy
        upstream = _StrictAuthUpstreamHTTPProxy("muse_user", "s3cr@t:pw")
        self.addCleanup(upstream.close)

        cfg = resolve_proxy_config(
            proxy_url=f"http://muse_user:s3cr%40t%3Apw@127.0.0.1:{upstream.port}",
            proxy_loopback=True,
        )
        assert cfg is not None
        with LocalAuthProxyForwarder(cfg) as fwd:
            # Plain HTTP request via local forwarder
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": fwd.local_url}))
            with opener.open(f"http://127.0.0.1:{target_port}/hello", timeout=5.0) as resp:
                body = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertIn("Proxied Page OK", body)

            # CONNECT tunnel via local forwarder
            with socket.create_connection(("127.0.0.1", fwd.port), timeout=5.0) as s:
                s.sendall(f"CONNECT 127.0.0.1:{target_port} HTTP/1.1\r\nHost: 127.0.0.1:{target_port}\r\n\r\n".encode("ascii"))
                conn_resp = s.recv(4096)
                self.assertIn(b"200 Connection Established", conn_resp)
                s.sendall(b"GET /via-connect HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
                chunks: list[bytes] = []
                while True:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                tun_resp = b"".join(chunks)
                self.assertIn(b"Proxied Page OK", tun_resp)

        self.assertGreaterEqual(len(upstream.seen_requests), 2)
        self.assertTrue(all(authed for _, _, authed in upstream.seen_requests))

        # 2. Wrong password returns 407 cleanly
        bad_cfg = resolve_proxy_config(
            proxy_url=f"http://muse_user:WRONG@127.0.0.1:{upstream.port}",
            proxy_loopback=True,
        )
        assert bad_cfg is not None
        with LocalAuthProxyForwarder(bad_cfg) as bad_fwd:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": bad_fwd.local_url}))
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(f"http://127.0.0.1:{target_port}/fail", timeout=5.0)
            self.assertEqual(ctx.exception.code, 407)

        # 3. Authenticated SOCKS5 upstream proxy
        socks_srv = _StrictAuthSOCKS5Proxy("socks_user", "socks_pass")
        self.addCleanup(socks_srv.close)
        socks_cfg = resolve_proxy_config(
            proxy_url=f"socks5h://socks_user:socks_pass@127.0.0.1:{socks_srv.port}",
            proxy_loopback=True,
        )
        assert socks_cfg is not None
        with LocalAuthProxyForwarder(socks_cfg) as socks_fwd:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": socks_fwd.local_url}))
            with opener.open(f"http://127.0.0.1:{target_port}/via-socks5", timeout=5.0) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("Proxied Page OK", resp.read().decode("utf-8"))
        self.assertGreaterEqual(socks_srv.authed_connections, 1)

    def test_phase_b_h4_plain_http_keepalive_no_stall_and_post_body(self) -> None:
        import time

        target = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ProxyTargetHandler)
        target_port = target.server_address[1]
        t_thr = threading.Thread(target=target.serve_forever, daemon=True)
        t_thr.start()
        self.addCleanup(target.shutdown)
        self.addCleanup(target.server_close)

        upstream = _StrictAuthUpstreamHTTPProxy("u", "p")
        self.addCleanup(upstream.close)

        cfg = resolve_proxy_config(proxy_url=f"http://u:p@127.0.0.1:{upstream.port}", proxy_loopback=True)
        assert cfg is not None
        with LocalAuthProxyForwarder(cfg) as fwd:
            # 1. Keep-alive GET where client does NOT close its write-half must finish in < 0.5s (no 2s stall!)
            t0 = time.perf_counter()
            with socket.create_connection(("127.0.0.1", fwd.port), timeout=5.0) as cli:
                cli.sendall(
                    f"GET http://127.0.0.1:{target_port}/fast HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{target_port}\r\n"
                    "Proxy-Connection: keep-alive\r\n"
                    "Connection: keep-alive\r\n\r\n".encode("ascii")
                )
                chunks: list[bytes] = []
                while True:
                    part = cli.recv(4096)
                    if not part:
                        break
                    chunks.append(part)
            elapsed = time.perf_counter() - t0
            raw_resp = b"".join(chunks)
            self.assertIn(b"Proxied Page OK", raw_resp)
            self.assertLess(elapsed, 0.75, f"Plain HTTP keep-alive stalled for {elapsed:.2f}s!")

            # 2. Plain HTTP POST with Content-Length forwards exact body without stalling
            t1 = time.perf_counter()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": fwd.local_url}))
            req = urllib.request.Request(
                f"http://127.0.0.1:{target_port}/echo",
                data=b"hello-proxy-body",
                method="POST",
                headers={"Content-Type": "text/plain"},
            )
            with opener.open(req, timeout=5.0) as resp:
                self.assertEqual(resp.read(), b"ECHO:hello-proxy-body")
            self.assertLess(time.perf_counter() - t1, 0.75)

    def test_phase_b_h3_socks5h_remote_dns_vs_socks5_local_dns_and_urllib_socks5(self) -> None:
        from skygravity.drivers.proxy import build_urllib_opener, stop_shared_proxy_forwarders

        target = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ProxyTargetHandler)
        target_port = target.server_address[1]
        t_thr = threading.Thread(target=target.serve_forever, daemon=True)
        t_thr.start()
        self.addCleanup(target.shutdown)
        self.addCleanup(target.server_close)
        self.addCleanup(stop_shared_proxy_forwarders)

        # 1. Unauthenticated socks5h:// MUST use LocalAuthProxyForwarder (Chrome doesn't support socks5h://)
        unauth_socks5h = _StrictAuthSOCKS5Proxy("", "")
        self.addCleanup(unauth_socks5h.close)
        cfg_5h = resolve_proxy_config(
            proxy_url=f"socks5h://127.0.0.1:{unauth_socks5h.port}",
            proxy_loopback=True,
        )
        assert cfg_5h is not None
        self.assertTrue(cfg_5h.needs_local_forwarder)

        with LocalAuthProxyForwarder(cfg_5h) as fwd:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": fwd.local_url}))
            with opener.open(f"http://localhost:{target_port}/dns-remote", timeout=5.0) as resp:
                self.assertIn("Proxied Page OK", resp.read().decode("utf-8"))
        # socks5h must send ATYP 0x03 (domain name 'localhost')
        self.assertTrue(
            any(atyp == 3 and host == "localhost" for atyp, host, _ in unauth_socks5h.seen_requests),
            f"Expected ATYP 3 domain for socks5h, got {unauth_socks5h.seen_requests}",
        )

        # 2. socks5:// resolves 'localhost' locally and sends ATYP 0x01/0x04 IP literal
        auth_socks5 = _StrictAuthSOCKS5Proxy("s_user", "s_pass")
        self.addCleanup(auth_socks5.close)
        cfg_5 = resolve_proxy_config(
            proxy_url=f"socks5://s_user:s_pass@127.0.0.1:{auth_socks5.port}",
            proxy_loopback=True,
        )
        assert cfg_5 is not None
        with LocalAuthProxyForwarder(cfg_5) as fwd:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": fwd.local_url}))
            with opener.open(f"http://localhost:{target_port}/dns-local", timeout=5.0) as resp:
                self.assertIn("Proxied Page OK", resp.read().decode("utf-8"))
        self.assertTrue(
            any(atyp in {1, 4} for atyp, _host, _ in auth_socks5.seen_requests),
            f"Expected ATYP 1/4 resolved IP for socks5, got {auth_socks5.seen_requests}",
        )

        # 3. build_urllib_opener honors authenticated SOCKS5 proxy via shared loopback forwarder
        opener_socks = build_urllib_opener(
            f"http://127.0.0.1:{target_port}/urllib-socks5",
            env={
                "SKYGRAVITY_PROXY_URL": f"socks5://s_user:s_pass@127.0.0.1:{auth_socks5.port}",
                "SKYGRAVITY_PROXY_LOOPBACK": "1",
            },
            bypass_loopback=False,
        )
        before_cnt = auth_socks5.authed_connections
        with opener_socks.open(f"http://127.0.0.1:{target_port}/urllib-socks5", timeout=5.0) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("Proxied Page OK", resp.read().decode("utf-8"))
        self.assertGreater(auth_socks5.authed_connections, before_cnt)

    def test_phase_b_h3_gemini_live_websocket_over_auth_http_connect_and_socks5(self) -> None:
        import wsproto
        from skygravity.providers.gemini_live import WsProtoAsyncTransport

        async def _run() -> None:
            # Start a tiny local wsproto WebSocket echo server
            async def handle_ws(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                ws = wsproto.WSConnection(wsproto.ConnectionType.SERVER)
                try:
                    while True:
                        data = await reader.read(65536)
                        if not data:
                            break
                        ws.receive_data(data)
                        for ev in ws.events():
                            if isinstance(ev, wsproto.events.Request):
                                writer.write(ws.send(wsproto.events.AcceptConnection()))
                                await writer.drain()
                            elif isinstance(ev, wsproto.events.TextMessage):
                                msg = json.loads(ev.data)
                                writer.write(
                                    ws.send(wsproto.events.TextMessage(data=json.dumps({"echo": msg.get("ping")})))
                                )
                                await writer.drain()
                            elif isinstance(ev, wsproto.events.CloseConnection):
                                writer.write(ws.send(ev.response()))
                                await writer.drain()
                                return
                finally:
                    writer.close()

            ws_srv = await asyncio.start_server(handle_ws, "127.0.0.1", 0)
            ws_port = int(ws_srv.sockets[0].getsockname()[1])

            http_proxy = _StrictAuthUpstreamHTTPProxy("ws_user", "ws_pass")
            socks_proxy = _StrictAuthSOCKS5Proxy("ws_socks", "ws_spass")
            prev_proxy = os.environ.get("SKYGRAVITY_PROXY_URL")
            prev_lp = os.environ.get("SKYGRAVITY_PROXY_LOOPBACK")
            try:
                # 1. WebSocket over authenticated HTTP CONNECT proxy
                os.environ["SKYGRAVITY_PROXY_URL"] = f"http://ws_user:ws_pass@127.0.0.1:{http_proxy.port}"
                os.environ["SKYGRAVITY_PROXY_LOOPBACK"] = "1"
                tr1 = WsProtoAsyncTransport(f"ws://127.0.0.1:{ws_port}/live", connect_timeout_s=5.0)
                await tr1.connect()
                await tr1.send_json({"ping": "via-http-connect"})
                reply1 = await tr1.recv_json()
                await tr1.close()
                self.assertEqual(reply1, {"echo": "via-http-connect"})
                self.assertTrue(
                    any(m == "CONNECT" and authed for m, _t, authed in http_proxy.seen_requests),
                    f"Expected authenticated CONNECT in {http_proxy.seen_requests}",
                )

                # 2. WebSocket over authenticated SOCKS5 proxy
                os.environ["SKYGRAVITY_PROXY_URL"] = f"socks5://ws_socks:ws_spass@127.0.0.1:{socks_proxy.port}"
                os.environ["SKYGRAVITY_PROXY_LOOPBACK"] = "1"
                tr2 = WsProtoAsyncTransport(f"ws://127.0.0.1:{ws_port}/live", connect_timeout_s=5.0)
                await tr2.connect()
                await tr2.send_json({"ping": "via-socks5"})
                reply2 = await tr2.recv_json()
                await tr2.close()
                self.assertEqual(reply2, {"echo": "via-socks5"})
                self.assertGreaterEqual(socks_proxy.authed_connections, 1)
            finally:
                if prev_proxy is None:
                    os.environ.pop("SKYGRAVITY_PROXY_URL", None)
                else:
                    os.environ["SKYGRAVITY_PROXY_URL"] = prev_proxy
                if prev_lp is None:
                    os.environ.pop("SKYGRAVITY_PROXY_LOOPBACK", None)
                else:
                    os.environ["SKYGRAVITY_PROXY_LOOPBACK"] = prev_lp
                http_proxy.close()
                socks_proxy.close()
                ws_srv.close()
                await ws_srv.wait_closed()

        asyncio.run(_run())


@unittest.skipUnless(find_chromium_executable(), "Headless Chromium/Chrome not installed in environment")
class RealHeadlessChromeAuthProxyE2ETests(unittest.IsolatedAsyncioTestCase):
    async def test_live_vm_headless_chrome_through_strict_authenticated_proxy_with_zero_arg_leak(self) -> None:
        target = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ProxyTargetHandler)
        target_port = target.server_address[1]
        t_thr = threading.Thread(target=target.serve_forever, daemon=True)
        t_thr.start()
        self.addCleanup(target.shutdown)
        self.addCleanup(target.server_close)

        upstream = _StrictAuthUpstreamHTTPProxy("muse_user", "s3cr@t:pw")
        self.addCleanup(upstream.close)

        proxy_env = {
            **os.environ,
            "HTTPS_PROXY": f"http://muse_user:s3cr%40t%3Apw@127.0.0.1:{upstream.port}",
            "HTTP_PROXY": f"http://muse_user:s3cr%40t%3Apw@127.0.0.1:{upstream.port}",
        }
        driver = CDPBrowserDriver(
            headless=True,
            width=1024,
            height=700,
            startup_timeout_s=15.0,
            proxy_loopback=True,
            env=proxy_env,
        )
        try:
            ok, detail = await asyncio.to_thread(driver.start)
            self.assertTrue(ok, f"Chrome failed to start with auth proxy: {detail}")
            self.assertIsNotNone(driver._proxy_forwarder)
            self.assertTrue(driver._proxy_forwarder.is_running)

            # Verify ZERO credentials leaked into Chrome CLI args or /proc/<pid>/environ on Linux
            if driver._proc is not None and sys.platform.startswith("linux"):
                pid = driver._proc.pid
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmdline = f.read().decode("utf-8", errors="replace")
                with open(f"/proc/{pid}/environ", "rb") as f:
                    proc_env = f.read().decode("utf-8", errors="replace")
                for secret in ("muse_user", "s3cr@t", "s3cr%40t"):
                    self.assertNotIn(secret, cmdline)
                    self.assertNotIn(secret, proc_env)
                self.assertIn(f"--proxy-server={driver._proxy_forwarder.local_url}", cmdline)

            orch = SkyGravityOrchestrator(
                config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
                driver=driver,
                decider=OfflineHeuristicDecider(),
            )
            opened = await orch.open_tab(
                f"http://127.0.0.1:{target_port}/proxy-e2e",
                wait_until="load",
            )
            self.assertTrue(opened["ok"], opened)
            tid = opened["tab"]["tab_id"]

            obs, _ = await orch.observe(tab_id=tid, include_frame=False)
            self.assertEqual(obs.window_title, "Proxied Page OK")

            # Confirm traffic actually traversed the strict authenticated upstream proxy!
            self.assertTrue(
                any("/proxy-e2e" in tgt and authed for _, tgt, authed in upstream.seen_requests),
                f"Expected authenticated upstream request for /proxy-e2e, got {upstream.seen_requests}",
            )

            # Interact with the proxied page via SkyGravity DSL
            out = await orch.execute_lines(['click @"Click Proxy Button"'], scene_revision=obs.scene_revision, tab_id=tid)
            self.assertTrue(out[0].ok, out)
            post_obs, _ = await orch.observe(tab_id=tid, include_frame=False)
            self.assertEqual(post_obs.window_title, "Proxied Clicked")

            # Status summary must include redacted proxy metadata and ZERO secrets
            status_json = json.dumps(orch.status_summary(), ensure_ascii=False)
            self.assertIn("uses_local_forwarder", status_json)
            for secret in ("muse_user", "s3cr@t", "s3cr%40t"):
                self.assertNotIn(secret, status_json)

            # Doctor check reports proxy without leaking credentials
            prev_https = os.environ.get("HTTPS_PROXY")
            try:
                os.environ["HTTPS_PROXY"] = f"http://muse_user:s3cr%40t%3Apw@127.0.0.1:{upstream.port}"
                doc_json = json.dumps(run_doctor(platform="browser"), ensure_ascii=False)
                self.assertIn('"name": "proxy"', doc_json)
                self.assertIn("auth=local_forwarder", doc_json)
                for secret in ("muse_user", "s3cr@t", "s3cr%40t"):
                    self.assertNotIn(secret, doc_json)
            finally:
                if prev_https is None:
                    os.environ.pop("HTTPS_PROXY", None)
                else:
                    os.environ["HTTPS_PROXY"] = prev_https
        finally:
            fwd = driver._proxy_forwarder
            await asyncio.to_thread(driver.close)
            if fwd is not None:
                self.assertFalse(fwd.is_running)


if __name__ == "__main__":
    unittest.main()
