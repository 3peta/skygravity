"""Authenticated HTTP/HTTPS/SOCKS5 proxy resolution and local loopback auth-injecting forwarder.

Chromium ignores credentials embedded in `--proxy-server` (and passing credentials in CLI args or child
process env leaks secrets to `ps` / `/proc`). When an authenticated proxy is configured via
`SKYGRAVITY_PROXY_URL`, `HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY`, or explicit driver arguments,
`LocalAuthProxyForwarder` binds strictly to `127.0.0.1:0` and transparently injects
`Proxy-Authorization` (or performs RFC 1929 SOCKS5 auth) for both HTTPS `CONNECT` tunnels and plain
HTTP requests without exposing credentials to Chromium or external interfaces.
"""

from __future__ import annotations

import atexit
import base64
import ipaddress
import os
import socket
import ssl
import struct
import threading
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

_SUPPORTED_SCHEMES: frozenset[str] = frozenset({"http", "https", "socks5", "socks5h"})
_PROXY_ENV_KEYS_TO_STRIP: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SKYGRAVITY_PROXY_URL",
    "SKYGRAVITY_PROXY_USERNAME",
    "SKYGRAVITY_PROXY_PASSWORD",
    "SKYGRAVITY_NO_PROXY",
)
_DEFAULT_LOOPBACK_BYPASS: tuple[str, ...] = ("localhost", "127.0.0.1", "[::1]")
_MAX_HEADER_BYTES = 65536


def _reject_crlf(value: str, label: str) -> str:
    if "\r" in value or "\n" in value or "\x00" in value:
        raise ValueError(f"Invalid control character in proxy {label}")
    return value


def _split_no_proxy(raw: str | Sequence[str] | None) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        items = [part.strip() for part in raw.replace(";", ",").split(",")]
    else:
        items = [str(part).strip() for part in raw]
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not item:
            continue
        _reject_crlf(item, "no_proxy")
        low = item.lower()
        if low not in seen:
            seen.add(low)
            out.append(item)
    return tuple(out)


def is_loopback_host(host: str) -> bool:
    """Return True when `host` resolves syntactically to a loopback host."""
    h = (host or "").strip().lower().strip("[]")
    if h in {"localhost", "127.0.0.1", "::1"} or h.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def host_matches_no_proxy(host: str, no_proxy: Sequence[str]) -> bool:
    """Evaluate standard NO_PROXY matching rules (wildcard, suffix domain, CIDR, exact host)."""
    h = (host or "").strip().lower().strip("[]")
    if not h:
        return False
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        ip_obj = ipaddress.ip_address(h)
    except ValueError:
        ip_obj = None

    for raw_rule in no_proxy:
        rule = raw_rule.strip().lower()
        if not rule or rule == "<-loopback>":
            continue
        if rule == "*":
            return True
        if "/" in rule and ip_obj is not None:
            try:
                if ip_obj in ipaddress.ip_network(rule, strict=False):
                    return True
            except ValueError:
                pass
            continue
        # Strip optional :port suffix on non-IPv6 rules
        if rule.startswith("["):
            rule_host = rule.split("]", 1)[0].lstrip("[")
        elif rule.count(":") == 1:
            rule_host = rule.split(":", 1)[0]
        else:
            rule_host = rule
        if rule_host.startswith("."):
            suffix = rule_host
            bare = rule_host[1:]
            if h == bare or h.endswith(suffix):
                return True
        elif h == rule_host or h.endswith("." + rule_host):
            return True
    return False


@dataclass(frozen=True, slots=True)
class ProxyConfig:
    """Normalized proxy configuration with safe redaction helpers."""

    scheme: str  # "http" | "https" | "socks5" | "socks5h"
    host: str
    port: int
    username: str = ""
    password: str = ""
    no_proxy: tuple[str, ...] = ()
    proxy_loopback: bool = False

    @property
    def has_auth(self) -> bool:
        return bool(self.username or self.password)

    @property
    def needs_local_forwarder(self) -> bool:
        """True when Chromium cannot use this proxy directly (credentials, HTTPS proxy, or socks5h remote DNS)."""
        return self.has_auth or self.scheme in {"https", "socks5h"}

    def safe_url(self) -> str:
        host_fmt = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        return f"{self.scheme}://{host_fmt}:{self.port}"

    def urllib_url(self) -> str:
        """Build URL including URL-encoded credentials for stdlib urllib ProxyHandler (never log!)."""
        host_fmt = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        if self.has_auth:
            u = urllib.parse.quote(self.username, safe="")
            p = urllib.parse.quote(self.password, safe="")
            return f"{self.scheme}://{u}:{p}@{host_fmt}:{self.port}"
        return f"{self.scheme}://{host_fmt}:{self.port}"

    def basic_auth_header(self) -> str:
        raw = f"{self.username}:{self.password}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")

    def chrome_bypass_list(self) -> str:
        """Build Chromium `--proxy-bypass-list` value preserving loopback safety unless proxy_loopback=True."""
        items: list[str] = []
        seen: set[str] = set()
        if self.proxy_loopback:
            items.append("<-loopback>")
            seen.add("<-loopback>")
        else:
            for item in _DEFAULT_LOOPBACK_BYPASS:
                items.append(item)
                seen.add(item.lower())
        for item in self.no_proxy:
            low = item.lower()
            if self.proxy_loopback and low in {"localhost", "127.0.0.1", "::1", "[::1]"}:
                continue
            if low not in seen:
                seen.add(low)
                items.append(item)
        return ";".join(items)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "configured": True,
            "scheme": self.scheme,
            "url": self.safe_url(),
            "has_auth": self.has_auth,
            "uses_local_forwarder": self.needs_local_forwarder,
            "no_proxy": list(self.no_proxy),
            "proxy_loopback": bool(self.proxy_loopback),
        }

    def __repr__(self) -> str:
        return (
            f"ProxyConfig(scheme={self.scheme!r}, url={self.safe_url()!r}, "
            f"has_auth={self.has_auth!r}, no_proxy={self.no_proxy!r})"
        )


def redact_proxy_url(raw_url: str) -> str:
    """Redact any embedded userinfo (username/password) from a raw proxy URL string, even if malformed."""
    text = str(raw_url or "")
    if "@" not in text:
        return text
    scheme_sep = text.find("://")
    if scheme_sep != -1:
        prefix = text[: scheme_sep + 3]
        rest = text[scheme_sep + 3 :]
    else:
        prefix = ""
        rest = text
    # Authority ends at first '/', '?', or '#'
    auth_end = len(rest)
    for sep in ("/", "?", "#"):
        idx = rest.find(sep)
        if idx != -1 and idx < auth_end:
            auth_end = idx
    authority = rest[:auth_end]
    tail = rest[auth_end:]
    if "@" not in authority:
        return text
    _, hostport = authority.rsplit("@", 1)
    return f"{prefix}***@{hostport}{tail}"


def resolve_proxy_config(
    *,
    proxy_url: str | None = None,
    proxy_username: str | None = None,
    proxy_password: str | None = None,
    no_proxy: str | Sequence[str] | None = None,
    proxy_loopback: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> ProxyConfig | None:
    """Resolve proxy settings from explicit args or env (`SKYGRAVITY_PROXY_URL`, `HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY`)."""
    environ = os.environ if env is None else env

    raw_url = (proxy_url or "").strip()
    if not raw_url:
        for key in (
            "SKYGRAVITY_PROXY_URL",
            "HTTPS_PROXY",
            "https_proxy",
            "HTTP_PROXY",
            "http_proxy",
            "ALL_PROXY",
            "all_proxy",
        ):
            val = str(environ.get(key) or "").strip()
            if val:
                raw_url = val
                break

    if not raw_url:
        return None

    _reject_crlf(raw_url, "url")
    candidate = raw_url if "://" in raw_url else f"http://{raw_url}"
    parsed = urllib.parse.urlsplit(candidate)
    scheme = (parsed.scheme or "http").strip().lower()
    if scheme not in _SUPPORTED_SCHEMES:
        raise ValueError(f"Unsupported proxy scheme {scheme!r} (supported: {sorted(_SUPPORTED_SCHEMES)})")

    host = (parsed.hostname or "").strip()
    if not host:
        raise ValueError(f"Proxy URL missing hostname: {redact_proxy_url(raw_url)!r}")
    _reject_crlf(host, "host")

    default_port = 1080 if scheme.startswith("socks") else (443 if scheme == "https" else 8080)
    try:
        port = int(parsed.port) if parsed.port is not None else default_port
    except ValueError as exc:
        raise ValueError(f"Invalid proxy port in {redact_proxy_url(raw_url)!r}") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"Proxy port out of range: {port}")

    url_user = urllib.parse.unquote(parsed.username) if parsed.username is not None else ""
    url_pass = urllib.parse.unquote(parsed.password) if parsed.password is not None else ""

    eff_user = (
        str(proxy_username)
        if proxy_username is not None
        else (str(environ.get("SKYGRAVITY_PROXY_USERNAME")) if environ.get("SKYGRAVITY_PROXY_USERNAME") is not None else url_user)
    )
    eff_pass = (
        str(proxy_password)
        if proxy_password is not None
        else (str(environ.get("SKYGRAVITY_PROXY_PASSWORD")) if environ.get("SKYGRAVITY_PROXY_PASSWORD") is not None else url_pass)
    )
    _reject_crlf(eff_user, "username")
    _reject_crlf(eff_pass, "password")

    if no_proxy is not None:
        eff_no_proxy = _split_no_proxy(no_proxy)
    else:
        raw_np = (
            str(environ.get("SKYGRAVITY_NO_PROXY") or "").strip()
            or str(environ.get("NO_PROXY") or "").strip()
            or str(environ.get("no_proxy") or "").strip()
        )
        eff_no_proxy = _split_no_proxy(raw_np)

    if proxy_loopback is None:
        env_lp = str(environ.get("SKYGRAVITY_PROXY_LOOPBACK") or "").strip().lower()
        eff_loopback = env_lp in {"1", "true", "yes", "on"}
    else:
        eff_loopback = bool(proxy_loopback)

    return ProxyConfig(
        scheme=scheme,
        host=host,
        port=port,
        username=eff_user,
        password=eff_pass,
        no_proxy=eff_no_proxy,
        proxy_loopback=eff_loopback,
    )


def strip_proxy_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of `env` with proxy variables (and embedded credentials) removed for child Chrome."""
    cleaned = dict(env)
    for key in _PROXY_ENV_KEYS_TO_STRIP:
        cleaned.pop(key, None)
    return cleaned


class _ExplicitProxyHandler(urllib.request.ProxyHandler):
    """ProxyHandler that honors explicit proxy mapping without re-evaluating process NO_PROXY env."""

    def proxy_open(self, req: Any, proxy: str, type: str) -> Any:  # noqa: A002
        orig_type = req.type
        proxy_type, user, password, hostport = urllib.request._parse_proxy(proxy)
        if proxy_type is None:
            proxy_type = orig_type
        if req.host and hostport:
            if user and password:
                user_pass = f"{urllib.parse.unquote(user)}:{urllib.parse.unquote(password)}"
                creds = base64.b64encode(user_pass.encode("utf-8")).decode("ascii").strip()
                req.add_header("Proxy-authorization", f"Basic {creds}")
            hostport = urllib.parse.unquote(hostport)
            req.set_proxy(hostport, proxy_type)
            if orig_type == proxy_type or orig_type == "https":
                return None
            return self.parent.open(req, timeout=req.timeout)
        return None


def build_urllib_opener(
    target_url: str,
    *,
    env: Mapping[str, str] | None = None,
    bypass_loopback: bool = True,
) -> urllib.request.OpenerDirector:
    """Build a urllib opener honoring `SKYGRAVITY_PROXY_URL`/standard proxy env while keeping loopback direct."""
    environ = os.environ if env is None else env
    handlers: list[Any] = []
    ca_cert = str(environ.get("SKYGRAVITY_CA_CERT") or "").strip()
    if ca_cert and os.path.isfile(ca_cert):
        try:
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=ca_cert)))
        except Exception:
            pass

    parsed = urllib.parse.urlsplit(str(target_url or ""))
    host = (parsed.hostname or "").strip()
    if bypass_loopback and is_loopback_host(host):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), *handlers)

    proxy_cfg = resolve_proxy_config(env=environ)
    if proxy_cfg is None:
        return urllib.request.build_opener(*handlers)
    if host_matches_no_proxy(host, proxy_cfg.no_proxy):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), *handlers)
    if proxy_cfg.scheme == "http":
        p_url = proxy_cfg.urllib_url()
        return urllib.request.build_opener(_ExplicitProxyHandler({"http": p_url, "https": p_url}), *handlers)
    if proxy_cfg.scheme in {"https", "socks5", "socks5h"}:
        fwd = get_shared_proxy_forwarder(proxy_cfg)
        return urllib.request.build_opener(
            _ExplicitProxyHandler({"http": fwd.local_url, "https": fwd.local_url}),
            *handlers,
        )
    return urllib.request.build_opener(*handlers)


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("Unexpected EOF while reading from socket")
        buf.extend(chunk)
    return bytes(buf)


def _recv_http_head(sock: socket.socket, max_bytes: int = _MAX_HEADER_BYTES) -> tuple[bytes, bytes]:
    """Read until CRLFCRLF; returns (head_without_delim, trailing_body_bytes)."""
    buf = bytearray()
    while True:
        idx = buf.find(b"\r\n\r\n")
        if idx != -1:
            return (bytes(buf[:idx]), bytes(buf[idx + 4 :]))
        if len(buf) >= max_bytes:
            raise ValueError("HTTP header block exceeded limit")
        chunk = sock.recv(4096)
        if not chunk:
            if not buf:
                return (b"", b"")
            raise EOFError("Connection closed before HTTP header terminator")
        buf.extend(chunk)


def _relay_one_way(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(16384)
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


def _relay_bidirectional(client: socket.socket, upstream: socket.socket) -> None:
    client.settimeout(None)
    upstream.settimeout(None)
    t = threading.Thread(target=_relay_one_way, args=(client, upstream), daemon=True)
    t.start()
    _relay_one_way(upstream, client)
    t.join(timeout=0.5)


def _forward_chunked_request_body(
    client_sock: socket.socket,
    upstream: socket.socket,
    trailing: bytes,
) -> None:
    """Forward an HTTP/1.1 Transfer-Encoding: chunked request body without waiting for client EOF."""
    buf = bytearray(trailing)

    def _fill_until(marker: bytes) -> int:
        while True:
            idx = buf.find(marker)
            if idx != -1:
                return idx
            chunk = client_sock.recv(16384)
            if not chunk:
                raise EOFError("Unexpected EOF inside chunked request body")
            buf.extend(chunk)

    while True:
        crlf_idx = _fill_until(b"\r\n")
        size_line = bytes(buf[:crlf_idx])
        size_token = size_line.split(b";", 1)[0].strip()
        chunk_size = int(size_token, 16)
        upstream.sendall(bytes(buf[: crlf_idx + 2]))
        del buf[: crlf_idx + 2]

        if chunk_size == 0:
            # Forward optional trailer headers terminated by CRLF
            while True:
                if len(buf) >= 2 and buf[:2] == b"\r\n":
                    upstream.sendall(b"\r\n")
                    del buf[:2]
                    return
                end_idx = buf.find(b"\r\n\r\n")
                if end_idx != -1:
                    upstream.sendall(bytes(buf[: end_idx + 4]))
                    del buf[: end_idx + 4]
                    return
                more = client_sock.recv(4096)
                if not more:
                    if buf:
                        upstream.sendall(bytes(buf))
                    return
                buf.extend(more)

        need = chunk_size + 2  # payload + trailing CRLF
        if buf:
            take = min(len(buf), need)
            upstream.sendall(bytes(buf[:take]))
            del buf[:take]
            need -= take
        while need > 0:
            part = client_sock.recv(min(16384, need))
            if not part:
                raise EOFError("Unexpected EOF while reading chunked payload")
            upstream.sendall(part)
            need -= len(part)


def _forward_http_exchange(
    client_sock: socket.socket,
    upstream: socket.socket,
    head_blob: bytes,
    raw_headers: Sequence[str],
    trailing: bytes,
) -> None:
    """Send a plain HTTP request (+ exact Content-Length/chunked body) and stream the response immediately.

    Avoids the 2-second keep-alive EOF stall caused by spawning a client->upstream relay thread
    when browsers keep the client connection open after sending a body-less GET request.
    """
    content_length: int | None = None
    is_chunked = False
    for h_line in raw_headers:
        if not h_line or ":" not in h_line:
            continue
        h_name, h_val = h_line.split(":", 1)
        h_low = h_name.strip().lower()
        val_clean = h_val.strip()
        if h_low == "transfer-encoding" and "chunked" in val_clean.lower():
            is_chunked = True
        elif h_low == "content-length":
            try:
                parsed_len = int(val_clean)
                if parsed_len >= 0:
                    content_length = parsed_len
            except ValueError:
                pass

    upstream.sendall(head_blob)
    if is_chunked:
        _forward_chunked_request_body(client_sock, upstream, trailing)
    elif content_length is not None and content_length > 0:
        sent = 0
        if trailing:
            take = min(len(trailing), content_length)
            upstream.sendall(trailing[:take])
            sent += take
        remaining = content_length - sent
        while remaining > 0:
            chunk = client_sock.recv(min(16384, remaining))
            if not chunk:
                break
            upstream.sendall(chunk)
            remaining -= len(chunk)

    upstream.settimeout(None)
    client_sock.settimeout(None)
    _relay_one_way(upstream, client_sock)


def _parse_host_port(authority: str, default_port: int) -> tuple[str, int]:
    raw = authority.strip()
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            raise ValueError(f"Malformed IPv6 authority: {authority!r}")
        host = raw[1:end]
        rest = raw[end + 1 :]
        port = int(rest[1:]) if rest.startswith(":") and rest[1:] else default_port
        return (host, port)
    if ":" in raw:
        host, p_str = raw.rsplit(":", 1)
        return (host.strip(), int(p_str))
    return (raw, default_port)


def _open_socks5_tunnel(proxy: ProxyConfig, target_host: str, target_port: int, timeout_s: float = 15.0) -> socket.socket:
    """Establish a SOCKS5/SOCKS5h tunnel (local DNS for socks5, remote DNS ATYP 0x03 for socks5h)."""
    sock = socket.create_connection((proxy.host, proxy.port), timeout=timeout_s)
    try:
        if proxy.has_auth:
            sock.sendall(b"\x05\x02\x00\x02")
        else:
            sock.sendall(b"\x05\x01\x00")
        ver, method = _recv_exact(sock, 2)
        if ver != 5 or method == 0xFF:
            raise OSError("SOCKS5 proxy rejected authentication methods")
        if method == 0x02:
            u_bytes = proxy.username.encode("utf-8")
            p_bytes = proxy.password.encode("utf-8")
            if len(u_bytes) > 255 or len(p_bytes) > 255:
                raise ValueError("SOCKS5 username/password exceeds 255 bytes")
            sock.sendall(b"\x01" + bytes([len(u_bytes)]) + u_bytes + bytes([len(p_bytes)]) + p_bytes)
            aver, status = _recv_exact(sock, 2)
            if aver != 1 or status != 0:
                raise PermissionError("SOCKS5 proxy authentication failed")
        elif method != 0x00:
            raise OSError(f"Unsupported SOCKS5 auth method selected: {method}")

        # Build CONNECT address payload:
        # - IP literal -> ATYP 0x01 (IPv4) / 0x04 (IPv6)
        # - socks5 -> resolve locally via DNS to IPv4/IPv6 (falling back to domain only if local DNS fails)
        # - socks5h -> always send domain via ATYP 0x03 for remote proxy DNS resolution
        addr_payload: bytes | None = None
        try:
            ip_obj = ipaddress.ip_address(target_host)
            addr_payload = (b"\x01" if isinstance(ip_obj, ipaddress.IPv4Address) else b"\x04") + ip_obj.packed
        except ValueError:
            if proxy.scheme == "socks5":
                try:
                    infos = socket.getaddrinfo(target_host, target_port, type=socket.SOCK_STREAM)
                    ipv6_fallback: bytes | None = None
                    for family, _st, _proto, _canon, sockaddr in infos:
                        if family == socket.AF_INET:
                            addr_payload = b"\x01" + ipaddress.IPv4Address(sockaddr[0]).packed
                            break
                        if family == socket.AF_INET6 and ipv6_fallback is None:
                            ipv6_fallback = b"\x04" + ipaddress.IPv6Address(sockaddr[0]).packed
                    if addr_payload is None and ipv6_fallback is not None:
                        addr_payload = ipv6_fallback
                except OSError:
                    addr_payload = None
            if addr_payload is None:
                h_bytes = target_host.encode("idna")
                if len(h_bytes) > 255:
                    raise ValueError("Target hostname too long for SOCKS5")
                addr_payload = b"\x03" + bytes([len(h_bytes)]) + h_bytes

        sock.sendall(b"\x05\x01\x00" + addr_payload + struct.pack("!H", int(target_port)))
        rep_head = _recv_exact(sock, 4)
        if rep_head[0] != 5 or rep_head[1] != 0:
            raise OSError(f"SOCKS5 CONNECT failed with reply code {rep_head[1]}")
        atyp = rep_head[3]
        if atyp == 1:
            _recv_exact(sock, 4 + 2)
        elif atyp == 3:
            alen = _recv_exact(sock, 1)[0]
            _recv_exact(sock, alen + 2)
        elif atyp == 4:
            _recv_exact(sock, 16 + 2)
        return sock
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


def open_proxied_socket(
    target_host: str,
    target_port: int,
    *,
    proxy: ProxyConfig,
    timeout_s: float = 15.0,
) -> socket.socket:
    """Open a TCP tunnel socket to (target_host, target_port) through an HTTP/HTTPS/SOCKS5/SOCKS5h proxy."""
    if proxy.scheme in {"socks5", "socks5h"}:
        return _open_socks5_tunnel(proxy, target_host, target_port, timeout_s=timeout_s)

    raw_sock = socket.create_connection((proxy.host, proxy.port), timeout=timeout_s)
    sock: socket.socket = raw_sock
    try:
        if proxy.scheme == "https":
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(raw_sock, server_hostname=proxy.host)
        host_fmt = f"[{target_host}]" if ":" in target_host and not target_host.startswith("[") else target_host
        authority = f"{host_fmt}:{int(target_port)}"
        lines = [f"CONNECT {authority} HTTP/1.1", f"Host: {authority}"]
        if proxy.has_auth:
            lines.append(f"Proxy-Authorization: {proxy.basic_auth_header()}")
        lines.append("Proxy-Connection: keep-alive")
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        resp_head, _ = _recv_http_head(sock)
        if not resp_head:
            raise OSError("Empty response from upstream proxy CONNECT")
        status_line = resp_head.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
        parts = status_line.split(" ", 2)
        code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 502
        if code == 407:
            raise PermissionError(f"Proxy authentication required: {status_line}")
        if not (200 <= code < 300):
            raise OSError(f"Upstream proxy CONNECT rejected with HTTP {code}: {status_line}")
        return sock
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


class LocalAuthProxyForwarder:
    """Zero-dependency loopback-only HTTP/CONNECT forwarder injecting upstream proxy credentials."""

    def __init__(self, proxy: ProxyConfig, *, connect_timeout_s: float = 15.0) -> None:
        self.proxy = proxy
        self.connect_timeout_s = max(1.0, float(connect_timeout_s))
        self._server_sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lock = threading.RLock()
        self._active_sockets: set[socket.socket] = set()
        self.port: int = 0

    @property
    def local_url(self) -> str:
        return f"http://127.0.0.1:{self.port}" if self.port else ""

    @property
    def is_running(self) -> bool:
        return self._server_sock is not None and not self._stop_event.is_set()

    def start(self) -> str:
        with self._lock:
            if self.is_running:
                return self.local_url
            self._stop_event.clear()
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(64)
            srv.settimeout(0.25)
            self.port = int(srv.getsockname()[1])
            self._server_sock = srv
            t = threading.Thread(target=self._accept_loop, name=f"skygravity-proxy-{self.port}", daemon=True)
            self._accept_thread = t
            t.start()
            return self.local_url

    def stop(self) -> None:
        with self._lock:
            self._stop_event.set()
            srv = self._server_sock
            self._server_sock = None
            thread = self._accept_thread
            self._accept_thread = None
            active = list(self._active_sockets)
            self._active_sockets.clear()
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        for s in active:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.5)
        self.port = 0

    def __enter__(self) -> LocalAuthProxyForwarder:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def _track(self, sock: socket.socket) -> None:
        with self._lock:
            self._active_sockets.add(sock)

    def _untrack(self, sock: socket.socket) -> None:
        with self._lock:
            self._active_sockets.discard(sock)

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            srv = self._server_sock
            if srv is None:
                break
            try:
                client_sock, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self._track(client_sock)
            threading.Thread(target=self._handle_client, args=(client_sock,), daemon=True).start()

    def _connect_http_upstream(self) -> socket.socket:
        raw_sock = socket.create_connection((self.proxy.host, self.proxy.port), timeout=self.connect_timeout_s)
        if self.proxy.scheme == "https":
            ctx = ssl.create_default_context()
            return ctx.wrap_socket(raw_sock, server_hostname=self.proxy.host)
        return raw_sock

    def _send_error(self, client_sock: socket.socket, status: str, body: str) -> None:
        payload = body.encode("utf-8", errors="replace")
        resp = (
            f"HTTP/1.1 {status}\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(payload)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii") + payload
        try:
            client_sock.sendall(resp)
        except OSError:
            pass

    def _handle_client(self, client_sock: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            client_sock.settimeout(self.connect_timeout_s)
            head_bytes, trailing = _recv_http_head(client_sock)
            if not head_bytes:
                return
            head_text = head_bytes.decode("latin-1")
            lines = head_text.split("\r\n")
            if not lines:
                return
            parts = lines[0].split(" ", 2)
            if len(parts) < 3:
                self._send_error(client_sock, "400 Bad Request", "Malformed proxy request line")
                return
            method, target, version = parts[0].upper(), parts[1], parts[2]
            raw_headers = lines[1:]

            if method == "CONNECT":
                target_host, target_port = _parse_host_port(target, 443)
                if not self.proxy.proxy_loopback and (
                    is_loopback_host(target_host) or host_matches_no_proxy(target_host, self.proxy.no_proxy)
                ):
                    upstream = socket.create_connection((target_host, target_port), timeout=self.connect_timeout_s)
                    self._track(upstream)
                    client_sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    if trailing:
                        upstream.sendall(trailing)
                    _relay_bidirectional(client_sock, upstream)
                    return

                if self.proxy.scheme in {"socks5", "socks5h"}:
                    upstream = _open_socks5_tunnel(self.proxy, target_host, target_port, timeout_s=self.connect_timeout_s)
                    self._track(upstream)
                    client_sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    if trailing:
                        upstream.sendall(trailing)
                    _relay_bidirectional(client_sock, upstream)
                    return

                # HTTP/HTTPS upstream proxy CONNECT with injected Proxy-Authorization
                upstream = self._connect_http_upstream()
                self._track(upstream)
                out_lines = [f"CONNECT {target} {version}"]
                has_host = False
                for h_line in raw_headers:
                    if not h_line or ":" not in h_line:
                        continue
                    h_name, _ = h_line.split(":", 1)
                    h_low = h_name.strip().lower()
                    if h_low in {"proxy-authorization", "proxy-connection"}:
                        continue
                    if h_low == "host":
                        has_host = True
                    out_lines.append(h_line)
                if not has_host:
                    out_lines.append(f"Host: {target}")
                if self.proxy.has_auth:
                    out_lines.append(f"Proxy-Authorization: {self.proxy.basic_auth_header()}")
                out_lines.append("Proxy-Connection: keep-alive")
                req_blob = ("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1")
                upstream.sendall(req_blob)

                resp_head, resp_trailing = _recv_http_head(upstream)
                if not resp_head:
                    self._send_error(client_sock, "502 Bad Gateway", "Empty upstream proxy response")
                    return
                client_sock.sendall(resp_head + b"\r\n\r\n")
                if resp_trailing:
                    client_sock.sendall(resp_trailing)
                status_line = resp_head.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
                status_parts = status_line.split(" ", 2)
                status_code = int(status_parts[1]) if len(status_parts) >= 2 and status_parts[1].isdigit() else 502
                if 200 <= status_code < 300:
                    if trailing:
                        upstream.sendall(trailing)
                    _relay_bidirectional(client_sock, upstream)
                return

            # Plain HTTP request (GET/POST/PUT/etc.)
            parsed_target = urllib.parse.urlsplit(target)
            target_host = (parsed_target.hostname or "").strip()
            target_port = int(parsed_target.port or (443 if parsed_target.scheme == "https" else 80))

            if self.proxy.scheme in {"socks5", "socks5h"} or (
                target_host
                and not self.proxy.proxy_loopback
                and (is_loopback_host(target_host) or host_matches_no_proxy(target_host, self.proxy.no_proxy))
            ):
                if not target_host:
                    self._send_error(client_sock, "400 Bad Request", "Absolute URL required for proxy request")
                    return
                if not self.proxy.proxy_loopback and (
                    is_loopback_host(target_host) or host_matches_no_proxy(target_host, self.proxy.no_proxy)
                ):
                    upstream = socket.create_connection((target_host, target_port), timeout=self.connect_timeout_s)
                else:
                    upstream = _open_socks5_tunnel(self.proxy, target_host, target_port, timeout_s=self.connect_timeout_s)
                self._track(upstream)
                origin_path = parsed_target.path or "/"
                if parsed_target.query:
                    origin_path = f"{origin_path}?{parsed_target.query}"
                out_lines = [f"{method} {origin_path} {version}"]
                has_host = False
                for h_line in raw_headers:
                    if not h_line or ":" not in h_line:
                        continue
                    h_name, _ = h_line.split(":", 1)
                    h_low = h_name.strip().lower()
                    if h_low in {"proxy-authorization", "proxy-connection", "connection", "keep-alive"}:
                        continue
                    if h_low == "host":
                        has_host = True
                    out_lines.append(h_line)
                if not has_host:
                    host_hdr = f"{target_host}:{target_port}" if target_port not in {80, 443} else target_host
                    out_lines.append(f"Host: {host_hdr}")
                out_lines.append("Connection: close")
                head_blob = ("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1")
                _forward_http_exchange(client_sock, upstream, head_blob, raw_headers, trailing)
                return

            # Forward plain HTTP request to upstream HTTP/HTTPS proxy with injected Proxy-Authorization
            upstream = self._connect_http_upstream()
            self._track(upstream)
            out_lines = [f"{method} {target} {version}"]
            for h_line in raw_headers:
                if not h_line or ":" not in h_line:
                    continue
                h_name, _ = h_line.split(":", 1)
                h_low = h_name.strip().lower()
                if h_low in {"proxy-authorization", "proxy-connection", "connection", "keep-alive"}:
                    continue
                out_lines.append(h_line)
            if self.proxy.has_auth:
                out_lines.append(f"Proxy-Authorization: {self.proxy.basic_auth_header()}")
            out_lines.append("Proxy-Connection: close")
            out_lines.append("Connection: close")
            head_blob = ("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1")
            _forward_http_exchange(client_sock, upstream, head_blob, raw_headers, trailing)
        except PermissionError as exc:
            self._send_error(client_sock, "407 Proxy Authentication Required", str(exc))
        except Exception as exc:
            self._send_error(client_sock, "502 Bad Gateway", f"Upstream proxy error: {exc}")
        finally:
            if upstream is not None:
                self._untrack(upstream)
                try:
                    upstream.close()
                except OSError:
                    pass
            self._untrack(client_sock)
            try:
                client_sock.close()
            except OSError:
                pass


_SHARED_FORWARDERS: dict[ProxyConfig, LocalAuthProxyForwarder] = {}
_SHARED_FORWARDER_LOCK = threading.Lock()


def get_shared_proxy_forwarder(proxy: ProxyConfig) -> LocalAuthProxyForwarder:
    """Return a lazily-started process-shared loopback forwarder for urllib/provider SOCKS5/HTTPS calls."""
    with _SHARED_FORWARDER_LOCK:
        existing = _SHARED_FORWARDERS.get(proxy)
        if existing is not None and existing.is_running:
            return existing
        fwd = LocalAuthProxyForwarder(proxy)
        fwd.start()
        _SHARED_FORWARDERS[proxy] = fwd
        return fwd


def stop_shared_proxy_forwarders() -> None:
    """Stop and clear all process-shared loopback proxy forwarders."""
    with _SHARED_FORWARDER_LOCK:
        items = list(_SHARED_FORWARDERS.values())
        _SHARED_FORWARDERS.clear()
    for fwd in items:
        try:
            fwd.stop()
        except Exception:
            pass


atexit.register(stop_shared_proxy_forwarders)


__all__ = [
    "LocalAuthProxyForwarder",
    "ProxyConfig",
    "build_urllib_opener",
    "get_shared_proxy_forwarder",
    "host_matches_no_proxy",
    "is_loopback_host",
    "open_proxied_socket",
    "redact_proxy_url",
    "resolve_proxy_config",
    "stop_shared_proxy_forwarders",
    "strip_proxy_env",
]
