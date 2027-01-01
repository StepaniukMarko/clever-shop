"""Phase 2F: SSRF. No test contacts the internet: name resolution and routing are replaced, the HTTP/TLS servers are local."""
import gzip
import socket
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import app as shop
import safe_http
from tests.conftest import admin_headers
from tests.test_upload_security import listing, make_png, uploads_dir  # noqa: F401

PUBLIC = "93.184.216.34"

BAD_IPS = [
    "127.0.0.1", "127.255.255.254", "0.0.0.0", "0.1.2.3", "10.0.0.1", "10.255.255.255", "172.16.0.1", "172.31.255.255", "192.168.1.1",   # loopback/private
    "169.254.0.1", "169.254.169.254", "169.254.170.2", "100.100.100.200", "100.64.0.1", "168.63.129.16", "192.0.0.192",                 # link-local, metadata, CGNAT
    "224.0.0.1", "239.255.255.250", "240.0.0.1", "255.255.255.255", "192.0.2.1", "198.51.100.7", "203.0.113.9", "198.18.0.1", "192.88.99.1",  # multicast/reserved/docs
    "::", "::1", "fe80::1", "fe80::1%eth0", "fec0::1", "fc00::1", "fd00:ec2::254", "fd12:3456::1", "ff02::1", "2001:db8::1", "100::1",
    "::ffff:127.0.0.1", "::ffff:169.254.169.254", "::ffff:10.0.0.1", "::ffff:8.8.8.8", "::127.0.0.1",                                   # IPv4 inside IPv6
    "64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe", "64:ff9b:1::1", "2002:7f00:1::", "2002:a9fe:a9fe::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2",
    "", "not-an-ip", None]


@pytest.mark.parametrize("ip", BAD_IPS)
def test_every_non_public_address_is_refused(ip):
    assert not safe_http.ip_is_public(ip)


@pytest.mark.parametrize("ip", ["8.8.8.8", "1.1.1.1", PUBLIC, "172.15.0.1", "172.32.0.1", "192.167.1.1", "2606:4700:4700::1111", "2a00:1450:4001:81b::200e"])
def test_public_addresses_are_allowed(ip):
    assert safe_http.ip_is_public(ip)


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "ftp://example.com/a", "gopher://example.com/_x", "dict://example.com:11211/", "data:text/html,x", "jar:http://a!/b", "//example.com/x", "example.com",
    "http://localhost/", "http://LOCALHOST./", "http://a.localhost/", "http://db.internal/", "http://metadata.google.internal/computeMetadata/v1/", "http://printer.local/",
    "http://example.com:22/", "http://example.com:5432/", "http://example.com:6379/", "https://example.com:8443/", "http://example.com:99999/", "http://example.com:0/",
    "http://user:pw@example.com/", "http://example.com@127.0.0.1/", "http://example.com\\@127.0.0.1/", "http://exa mple.com/", "http://example.com/\r\nHost: x", "http://example.com/\x00",
    "http://", "http:///x", "http://[::1", "http://[fe80::1%25eth0]/", "http://" + "a" * 3000 + ".com/", "", None, 5, ["http://a"]])
def test_forbidden_url_forms_are_refused_before_any_lookup(url, monkeypatch):
    monkeypatch.setattr(safe_http, "_resolve", lambda *a: pytest.fail("must not resolve"))
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("must not connect"))
    with pytest.raises(safe_http.BlockedAddress):
        safe_http.fetch(url)


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://[::ffff:a9fe:a9fe]/", "http://2130706433/", "http://0x7f000001/", "http://0x7f.1/",
                                 "http://0177.0.0.1/", "http://127.1/", "http://0/", "http://169.254.169.254/latest/meta-data/", "http://2852039166/",
                                 "http://\uff11\uff12\uff17.0.0.1/", "http://127\u30020\u30020\u30021/", "http://[fd00:ec2::254]/", "http://10.0.0.5/", "https://192.168.0.1/"])
def test_ip_literals_in_any_notation_are_refused_with_the_real_resolver(url, monkeypatch):
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("must not connect"))
    with pytest.raises(safe_http.FetchError):
        safe_http.fetch(url, timeout=5)


@pytest.mark.parametrize("bad", ["127.0.0.1", "169.254.169.254", "::1", "fd00:ec2::254", "224.0.0.1", "240.0.0.1"])
@pytest.mark.parametrize("position", [0, 1])
def test_one_bad_address_among_good_ones_refuses_the_host(bad, position, monkeypatch):
    ips = [PUBLIC]
    ips.insert(position, bad)
    monkeypatch.setattr(safe_http, "_resolve", lambda *a: ips)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("must not connect"))
    with pytest.raises(safe_http.BlockedAddress):
        safe_http.fetch("https://shop.example/x")


# ------------------------------------------------------------------ a fake internet
class PublicSocket(socket.socket):
    """A socket to the local test server that reports the public address it stands for."""
    def getpeername(self):
        return (PUBLIC, 80)


class Net:
    def __init__(self, port):
        self.port, self.dns, self.lookups, self.dialled, self.seen = port, {}, [], [], []
        self.routes, self.spoof = {}, True

    def resolve(self, host, port, *a, **k):
        self.lookups.append(host)
        ans = self.dns.get(host, [PUBLIC])
        ip = ans.pop(0) if len(ans) > 1 else ans[0]
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    def connect(self, addr, timeout=None, **k):
        self.dialled.append(addr[0])
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)        # not create_connection: it would use the replaced resolver
        s.settimeout(timeout)
        s.connect(("127.0.0.1", self.port))
        if not self.spoof:
            return s
        p = PublicSocket(s.family, s.type, s.proto, fileno=s.detach())
        p.settimeout(timeout)
        return p


def serve(tls=None):
    net = Net(0)

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            net.seen.append((self.headers.get("Host"), self.path))
            fn = net.routes.get(self.path)
            if fn:
                try:
                    return fn(self)
                except OSError:
                    return None
            self.send_error(404)

        def log_message(self, *a): pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    srv.handle_error = lambda *a: None
    if tls:
        srv.socket = tls.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
    net.port = srv.server_address[1]
    return srv, net


def send(body=b"", status=200, **headers):
    def fn(h):
        h.send_response(status)
        for k, v in headers.items():
            h.send_header(k.replace("_", "-"), v)
        if "Content_Length" not in headers:
            h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)
    return fn


@pytest.fixture()
def net(monkeypatch):
    srv, n = serve()
    monkeypatch.setattr(socket, "getaddrinfo", n.resolve)
    monkeypatch.setattr(socket, "create_connection", n.connect)
    yield n
    srv.shutdown()
    srv.server_close()


def test_a_public_page_is_fetched_by_address_with_the_right_host_header(net):
    net.routes["/a?b=1"] = send("Привіт".encode(), Content_Type="text/html; charset=utf-8")
    r = safe_http.fetch("http://shop.example/a?b=1#frag")
    assert (r.status, r.text) == (200, "Привіт")
    assert net.dialled == [PUBLIC] and net.seen == [("shop.example", "/a?b=1")]      # dialled the address, not the name


def test_dns_rebinding_cannot_change_the_target(net):
    net.dns["evil.example"] = [PUBLIC, "127.0.0.1", "127.0.0.1"]                     # first answer public, every later one internal
    net.routes["/"] = send(b"ok")
    assert safe_http.fetch("http://evil.example/").body == b"ok"
    assert net.lookups == ["evil.example"] and net.dialled == [PUBLIC]              # one lookup only; the connection uses its result
    with pytest.raises(safe_http.BlockedAddress):                                    # the rebound name is refused next time
        safe_http.fetch("http://evil.example/")


def test_rebinding_between_redirects_is_caught(net):
    net.dns["evil.example"] = [PUBLIC, "169.254.169.254"]
    net.routes["/"] = send(status=302, Location="/latest/meta-data/")
    with pytest.raises(safe_http.BlockedAddress):
        safe_http.fetch("http://evil.example/")
    assert net.dialled == [PUBLIC] and [p for _, p in net.seen] == ["/"]


def test_the_connected_peer_is_checked_too(net):
    net.spoof = False                                                                # the network really leads to 127.0.0.1
    net.routes["/"] = send(b"internal")
    with pytest.raises(safe_http.BlockedAddress):
        safe_http.fetch("http://shop.example/")
    assert net.seen == []                                                            # not a byte was sent


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("target", ["http://127.0.0.1/admin", "http://localhost/", "http://169.254.169.254/latest/meta-data/", "http://[::1]/", "//10.0.0.1/", "file:///etc/passwd",
                                    "http://internal.example/", "http://shop.example:5432/", "http://x@shop.example/"])
def test_redirect_to_a_forbidden_target_is_refused(net, code, target):
    net.dns["internal.example"] = ["192.168.0.10"]
    net.dns["127.0.0.1"], net.dns["169.254.169.254"], net.dns["::1"], net.dns["10.0.0.1"] = ["127.0.0.1"], ["169.254.169.254"], ["::1"], ["10.0.0.1"]
    net.routes["/"] = send(status=code, Location=target)
    with pytest.raises(safe_http.BlockedAddress):
        safe_http.fetch("http://shop.example/")
    assert len(net.seen) == 1


def test_redirects_to_public_pages_work_but_are_limited(net):
    net.routes["/1"] = send(status=302, Location="http://cdn.example/2")
    net.routes["/2"] = send(b"final")
    net.routes["/loop"] = send(status=302, Location="/loop")
    assert safe_http.fetch("http://shop.example/1").body == b"final"
    assert net.lookups == ["shop.example", "cdn.example"]
    with pytest.raises(safe_http.FetchError):
        safe_http.fetch("http://shop.example/loop")
    assert len([1 for _, p in net.seen if p == "/loop"]) == safe_http.MAX_REDIRECTS + 1


def test_size_limits_declared_streamed_and_compressed(net):
    net.routes["/declared"] = send(b"x", Content_Length="999999999")
    net.routes["/lies"] = lambda h: (h.send_response(200), h.end_headers(), h.wfile.write(b"x" * 300_000))
    net.routes["/bomb"] = send(gzip.compress(b"\0" * 50_000_000), Content_Encoding="gzip")
    net.routes["/gzip"] = send(gzip.compress(b"hello" * 100), Content_Encoding="gzip")
    net.routes["/br"] = send(b"x", Content_Encoding="br")
    for path in ("/declared", "/lies", "/bomb"):
        with pytest.raises(safe_http.TooLarge):
            safe_http.fetch("http://shop.example" + path, max_bytes=100_000)
    assert safe_http.fetch("http://shop.example/gzip").body == b"hello" * 100
    with pytest.raises(safe_http.FetchError):
        safe_http.fetch("http://shop.example/br")


@pytest.mark.parametrize("part", ["headers", "body"])
def test_total_deadline_stops_a_server_that_drips_bytes(net, part):
    def drip(h):
        h.wfile.write(b"HTTP/1.1 200 OK\r\n" + (b"" if part == "headers" else b"\r\n"))
        for _ in range(100):
            h.wfile.write(b"X" if part == "body" else b"A: b\r\n")
            time.sleep(0.05)
    net.routes["/"] = drip
    t = time.monotonic()
    with pytest.raises(safe_http.FetchError):
        safe_http.fetch("http://shop.example/", timeout=0.6)
    assert time.monotonic() - t < 2.5


def test_a_truncated_download_is_an_error(net):
    net.routes["/short"] = send(b"half", Content_Length="100")
    net.routes["/cutgz"] = send(gzip.compress(b"hello" * 1000)[:20], Content_Encoding="gzip")
    for p in ("/short", "/cutgz"):
        with pytest.raises(safe_http.FetchError):
            safe_http.fetch("http://shop.example" + p)


def test_a_hanging_resolver_does_not_hang_the_request(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: time.sleep(3))
    t = time.monotonic()
    with pytest.raises(safe_http.FetchError):
        safe_http.fetch("http://shop.example/", timeout=0.4)
    assert time.monotonic() - t < 2


def test_environment_proxies_are_ignored(net, monkeypatch):
    for k in ("http_proxy", "HTTP_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.setenv(k, "http://127.0.0.1:1")
    net.routes["/"] = send(b"direct")
    assert safe_http.fetch("http://shop.example/").body == b"direct" and net.dialled == [PUBLIC]


def test_tls_is_verified_against_the_host_name_although_an_address_is_dialled(tmp_path, monkeypatch):
    key, crt = str(tmp_path / "k.pem"), str(tmp_path / "c.pem")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", crt, "-days", "2", "-subj", "/CN=shop.example",
                    "-addext", "subjectAltName=DNS:shop.example"], check=True, capture_output=True)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(crt, key)
    srv, n = serve(ctx)
    try:
        monkeypatch.setattr(socket, "getaddrinfo", n.resolve)
        monkeypatch.setattr(socket, "create_connection", n.connect)
        n.routes["/"] = send(b"secure")
        n.routes["/down"] = send(status=302, Location="http://shop.example/")
        with pytest.raises(safe_http.FetchError):                                    # unknown CA
            safe_http.fetch("https://shop.example/", timeout=5)
        monkeypatch.setattr(safe_http.certifi, "where", lambda: crt)
        assert safe_http.fetch("https://shop.example/", timeout=5).body == b"secure"
        with pytest.raises(safe_http.FetchError):                                    # right address, wrong name
            safe_http.fetch("https://other.example/", timeout=5)
        with pytest.raises(safe_http.BlockedAddress):
            safe_http.fetch("https://shop.example/down", timeout=5)
    finally:
        srv.shutdown()
        srv.server_close()


# ------------------------------------------------------------------ the real endpoints
TARGETS = ["http://127.0.0.1/", "http://localhost/", "http://169.254.169.254/latest/meta-data/", "http://[::1]/", "http://10.0.0.1/", "file:///etc/passwd", "http://127.0.0.1:5432/", "http://2130706433/"]


@pytest.mark.parametrize("url", TARGETS)
def test_endpoints_refuse_internal_targets_and_store_nothing(client, make_product, uploads_dir, monkeypatch, url):
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("must not connect"))
    monkeypatch.setattr(shop.requests, "get", lambda *a, **k: pytest.fail("must not use requests for a user URL"))
    pid, h = make_product(), admin_headers(client)
    for path, body in (("/api/proxy-image", {"url": url}), ("/api/parse-url", {"url": url}), ("/api/import/set-photo", {"product_id": pid, "image_url": url})):
        r = client.post(path, json=body, headers=h)
        assert r.status_code == 400 and "127.0.0.1" not in r.get_data(as_text=True), path
    assert listing(uploads_dir) == []
    with shop.app.app_context():
        assert not shop.db.session.get(shop.Product, pid).image_url


def test_endpoints_need_an_administrator(client, make_product):
    from tests.conftest import fetch_csrf
    h = {"X-CSRFToken": fetch_csrf(client)}
    for path in ("/api/proxy-image", "/api/parse-url", "/api/import/set-photo"):
        assert client.post(path, json={"url": "http://shop.example/", "product_id": 1, "image_url": "http://a.example/"}, headers=h).status_code == 401


def test_downloaded_files_are_checked_by_content_not_by_the_declared_type(client, make_product, uploads_dir, net):
    net.routes["/fake.jpg"] = send(b"<html><script>alert(1)</script></html>" * 10, Content_Type="image/jpeg")
    net.routes["/svg"] = send(b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>' * 5, Content_Type="image/png")
    net.routes["/real"] = send(make_png(), Content_Type="text/html")
    net.routes["/hop"] = send(status=302, Location="http://127.0.0.1/real")
    net.dns["127.0.0.1"] = ["127.0.0.1"]
    pid, h = make_product(), admin_headers(client)
    for path in ("/fake.jpg", "/svg", "/hop"):
        for ep, body in (("/api/proxy-image", {"url": "http://cdn.example" + path}), ("/api/import/set-photo", {"product_id": pid, "image_url": "http://cdn.example" + path})):
            assert client.post(ep, json=body, headers=h).status_code == 400, path
    assert listing(uploads_dir) == []
    r = client.post("/api/import/set-photo", json={"product_id": pid, "image_url": "http://cdn.example/real"}, headers=h)
    assert r.status_code == 200 and r.get_json()["url"].endswith(".png") and len(listing(uploads_dir)) == 1


@pytest.mark.parametrize("path", ["/static/../app.py", "/static/uploads/../../.env", "/static/a/b/c.png", "/static//x", "/uploads/x.png"])
def test_local_paths_cannot_leave_the_static_folder(client, make_product, path):
    h = admin_headers(client)
    assert client.post("/api/import/set-photo", json={"product_id": make_product(), "image_url": path}, headers=h).status_code == 400
    assert client.post("/api/proxy-image", json={"url": path}, headers=h).status_code == 400


def test_parser_works_for_public_pages_and_stops_at_a_bad_redirect(client, net, monkeypatch):
    monkeypatch.setattr(shop, "_translate_to_ukrainian", lambda t: t)
    page = b'<html><head><meta property="og:title" content="Tee"><meta property="og:image" content="https://cdn.example/p.jpg"></head>' + b"<p>x</p>" * 100
    net.routes["/p"] = send(page, Content_Type="text/html")
    net.routes["/bad"] = send(status=302, Location="http://127.0.0.1/")
    net.dns["127.0.0.1"] = ["127.0.0.1"]
    h = admin_headers(client)
    r = client.post("/api/parse-url", json={"url": "http://some.example/p"}, headers=h)
    assert r.status_code == 200 and r.get_json()["name"] == "Tee" and r.get_json()["images"] == ["https://cdn.example/p.jpg"]
    net.seen.clear()
    assert client.post("/api/parse-url", json={"url": "http://some.example/bad"}, headers=h).status_code == 400
    assert len(net.seen) == 1                                       # no retries with other headers, nothing sent to the third-party renderer


def test_source_never_opens_a_variable_url_with_requests():
    """Guard for future edits: outside safe_http only fixed hosts may be called."""
    import os, re
    from tests.conftest import ROOT
    found = []
    for root, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in ("tests", "dev", ".git", "__pycache__", "migrations", "static")]
        for f in files:
            if f.endswith(".py") and f != "test_app.py":
                src = open(os.path.join(root, f), encoding="utf-8").read()
                found += [(f, m) for m in re.findall(r"(?:requests\.(?:get|post|put|head|request|Session)|urlopen)\(\s*([^,\s)]+)", src)]
    assert sorted(found) == sorted([("app.py", 'f"https://api.telegram.org/bot{token}/sendMessage"')] * 2 + [("app.py", "url"), ("app.py", "'https://serpapi.com/search.json'"),
                                    ("payments.py", "API_REQUEST"), ("photo_provider.py", "'https://www.googleapis.com/customsearch/v1'")])
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    assert "url = f'https://translate.googleapis.com/" in src        # the one named `url`: fixed host, text is percent-encoded
