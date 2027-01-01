"""SSRF-safe HTTP client for every URL that comes (directly or indirectly) from a request. Phase 2F.

Why not `requests` + a host check: requests resolves the name AGAIN when it connects, so a DNS answer that changed in between
(DNS rebinding) or a redirect to an internal address bypasses any check made beforehand. Here:

  1. the URL is parsed once; only http/https on ports 80/443, no credentials, no odd characters;
  2. the host is resolved once and EVERY returned address must be public. One bad address refuses the whole host;
  3. the socket is opened to one of those checked ADDRESSES (never to the name) and the peer address is re-checked, so there is
     no second lookup to poison. TLS still verifies the certificate against the host NAME;
  4. redirects are followed by hand (max 3) and each hop goes through 1-3 again; https -> http is refused;
  5. total wall-clock deadline (DNS, connect, headers, body), response size cap before and after decompression;
  6. environment proxies are ignored (a proxy would resolve the name itself and defeat 2-3).
"""
import http.client
import ipaddress
import re
import socket
import ssl
import threading
import time
import zlib
from urllib.parse import urljoin, urlsplit

import certifi

ALLOWED_PORTS = {"http": 80, "https": 443}
MAX_REDIRECTS = 3
MAX_URL_LENGTH = 2048
CHUNK = 16384


class FetchError(Exception):
    """Download failed (network, size, protocol). `public` is safe to show to the administrator."""
    public = "Не вдалося завантажити адресу."


class BlockedAddress(FetchError):
    """Refused by policy before anything was sent."""
    public = "Цю адресу заборонено: дозволені лише публічні сайти http/https."


class TooLarge(FetchError):
    public = "Відповідь завелика."


# Not covered (or not reliably covered across Python versions) by ipaddress.is_global:
_DENY = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24",
    "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
    "168.63.129.16/32",                       # Azure platform/metadata endpoint: a PUBLIC address, so no generic rule catches it
    "::/96",                                  # unspecified, loopback, deprecated IPv4-compatible
    "::ffff:0:0/96", "::ffff:0:0:0/96",       # IPv4-mapped / translated
    "64:ff9b::/96", "64:ff9b:1::/48",         # NAT64: could reach an internal IPv4 through a gateway
    "100::/64", "2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20", "5f00::/16",   # discard, Teredo/special, docs, 6to4, SRv6
    "fc00::/7", "fe80::/10", "fec0::/10", "ff00::/8")]
_DENY_NAMES = {"localhost", "metadata", "metadata.google.internal"}
_DENY_SUFFIXES = (".localhost", ".local", ".internal", ".intranet", ".lan", ".home.arpa", ".corp", ".home")


def ip_is_public(value):
    """True only for an address on the public internet. Unparseable -> False (fail closed)."""
    try:
        ip = ipaddress.ip_address(str(value).split("%")[0])
    except ValueError:
        return False
    if any(ip in net for net in _DENY if net.version == ip.version):
        return False
    return bool(ip.is_global and not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                                      or ip.is_reserved or ip.is_unspecified))


def split_url(url):
    """-> (scheme, ascii host, port, request target). Raises BlockedAddress."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH or re.search(r"[\x00-\x20\x7f\\]", url):
        raise BlockedAddress("malformed url")
    try:
        u = urlsplit(url)
        host, port = u.hostname, u.port
    except ValueError:
        raise BlockedAddress("malformed url")
    scheme = u.scheme.lower()
    if scheme not in ALLOWED_PORTS:
        raise BlockedAddress("scheme")
    if not host or "@" in u.netloc:
        raise BlockedAddress("host or credentials")
    port = ALLOWED_PORTS[scheme] if port is None else port
    if port not in ALLOWED_PORTS.values():
        raise BlockedAddress("port")
    host = host.rstrip(".").lower()
    if ":" not in host:
        try:
            host = host.encode("idna").decode("ascii").lower()      # also folds full-width digits/dots to ASCII
        except UnicodeError:
            raise BlockedAddress("host")
        if not re.fullmatch(r"[a-z0-9._-]{1,253}", host):
            raise BlockedAddress("host")
        if host in _DENY_NAMES or host.endswith(_DENY_SUFFIXES):
            raise BlockedAddress("internal name")
    elif "%" in host:
        raise BlockedAddress("zone id")
    target = re.sub(r"[^\x21-\x7e]", lambda m: "".join("%%%02X" % b for b in m.group(0).encode("utf-8")), u.path or "/")
    if u.query:
        target += "?" + re.sub(r"[^\x21-\x7e]", lambda m: "".join("%%%02X" % b for b in m.group(0).encode("utf-8")), u.query)
    return scheme, host, port, target


def _resolve(host, port, timeout):
    """getaddrinfo has no timeout of its own, so it runs in a daemon thread. -> list of address strings"""
    box = {}

    def work():
        try:
            box["r"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        except Exception as e:
            box["e"] = e
    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(max(0.1, timeout))
    if "r" not in box:
        raise FetchError("dns")
    return list(dict.fromkeys(r[4][0] for r in box["r"]))


def resolve_public(host, port, timeout=5.0):
    """Resolve and require EVERY address to be public. -> addresses to connect to"""
    ips = _resolve(host, port, timeout)
    if not ips:
        raise FetchError("dns")
    if not all(ip_is_public(ip) for ip in ips):
        raise BlockedAddress("non-public address")
    return ips


def check_url(url, timeout=5.0):
    """Policy check only (used before a URL is handed to a third-party renderer). Raises BlockedAddress/FetchError."""
    _, host, port, _ = split_url(url)
    resolve_public(host, port, timeout)


def _tls_context():
    return ssl.create_default_context(cafile=certifi.where())


def _connect(scheme, host, port, ips, deadline):
    last = None
    for ip in ips[:4]:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        try:
            sock = socket.create_connection((ip, port), timeout=min(6.0, left))      # an address, never the name
        except OSError as e:
            last = e
            continue
        try:
            if not ip_is_public(sock.getpeername()[0]):
                raise BlockedAddress("peer")
            if scheme == "https":
                sock = _tls_context().wrap_socket(sock, server_hostname=host)
            return sock
        except BlockedAddress:
            sock.close()
            raise
        except (OSError, ValueError) as e:
            sock.close()
            last = e
    raise FetchError("connect") from last


class _Response:
    __slots__ = ("status", "headers", "body", "url")

    def __init__(self, status, headers, body, url):
        self.status, self.headers, self.body, self.url = status, headers, body, url

    @property
    def text(self):
        m = re.search(r"charset=[\"']?([A-Za-z0-9_.:-]+)", self.headers.get("content-type", ""))
        try:
            return self.body.decode(m.group(1) if m else "utf-8", "replace")
        except LookupError:
            return self.body.decode("utf-8", "replace")


def _read_body(resp, max_bytes, deadline):
    length = resp.getheader("Content-Length")
    if length and length.isdigit() and int(length) > max_bytes:
        raise TooLarge("declared length")
    enc = (resp.getheader("Content-Encoding") or "identity").strip().lower()
    if enc in ("", "identity"):
        inflate = None
    elif enc in ("gzip", "x-gzip", "deflate"):
        inflate = zlib.decompressobj(47)               # gzip or zlib wrapper, output bounded below (decompression bombs)
    else:
        raise FetchError("content-encoding")
    out, raw = bytearray(), 0
    while True:
        if time.monotonic() > deadline:
            raise FetchError("deadline")
        chunk = resp.read1(CHUNK)
        if not chunk:
            break
        raw += len(chunk)
        out += inflate.decompress(chunk, max_bytes + 1 - len(out)) if inflate else chunk
        if raw > max_bytes or len(out) > max_bytes or (inflate and inflate.unconsumed_tail):
            raise TooLarge("body")
    # The watchdog ends a transfer by closing the socket, which looks like a normal end of data: never accept a cut-off body.
    if time.monotonic() >= deadline or (length and length.isdigit() and raw != int(length)) or (inflate and not inflate.eof):
        raise FetchError("incomplete")
    return bytes(out)


def _one_request(url, headers, max_bytes, deadline):
    scheme, host, port, target = split_url(url)
    ips = resolve_public(host, port, min(5.0, deadline - time.monotonic()))
    sock = _connect(scheme, host, port, ips, deadline)
    # Hard stop: a server that drips one byte at a time never trips a per-read timeout, so the socket is shut at the deadline.
    killer = threading.Timer(max(0.05, deadline - time.monotonic()), lambda: _kill(sock))
    killer.daemon = True
    killer.start()
    try:
        sock.settimeout(max(0.05, min(10.0, deadline - time.monotonic())))
        conn = http.client.HTTPConnection(host, port)
        conn.sock = sock                                # already connected and verified; http.client must not connect by itself
        conn.auto_open = 0
        default = ALLOWED_PORTS[scheme] == port
        bare = f"[{host}]" if ":" in host else host
        conn.putrequest("GET", target, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", bare if default else f"{bare}:{port}")
        conn.putheader("Accept-Encoding", "identity")
        conn.putheader("Connection", "close")
        for k, v in (headers or {}).items():
            if k.lower() not in ("host", "accept-encoding", "connection", "content-length", "transfer-encoding"):
                conn.putheader(k, v)
        conn.endheaders()
        resp = conn.getresponse()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        if resp.status in (301, 302, 303, 307, 308):
            return resp.status, hdrs, b""
        return resp.status, hdrs, _read_body(resp, max_bytes, deadline)
    except FetchError:
        raise
    except (OSError, http.client.HTTPException, ValueError, zlib.error) as e:
        raise FetchError("transfer") from e
    finally:
        killer.cancel()
        sock.close()


def _kill(sock):
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:
        pass


def fetch(url, headers=None, max_bytes=8 * 1024 * 1024, timeout=20.0, max_redirects=MAX_REDIRECTS):
    """GET a public URL. -> _Response (any final HTTP status). Raises BlockedAddress / TooLarge / FetchError."""
    deadline = time.monotonic() + timeout
    for _ in range(max_redirects + 1):
        status, hdrs, body = _one_request(url, headers, max_bytes, deadline)
        if status not in (301, 302, 303, 307, 308):
            return _Response(status, hdrs, body, url)
        loc = hdrs.get("location")
        if not loc:
            raise FetchError("redirect without location")
        new = urljoin(url, loc)
        if url.lower().startswith("https:") and not new.lower().startswith("https:"):
            raise BlockedAddress("redirect downgrade")
        url = new
    raise FetchError("too many redirects")
