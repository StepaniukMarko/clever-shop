"""Phase 2C: legacy /api/upload and /api/upload-multiple (CSRF, auth, real-format check, size/count limits, safe names),
remote-image savers, and the old-admin notice. All files are synthetic."""
import io
import os
import re
import struct
import zlib

import pytest
from tests.conftest import sign_in

import app as shop
from catalog import uploads as up


# ---------------------------------------------------------------- synthetic, structurally valid images
def _chunk(t, d):
    c = struct.pack(">I", len(d)) + t + d
    return c + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)


def make_png(pad=0):
    raw = b"".join(b"\x00" + b"\x39\xb5\x26" * 8 for _ in range(8))
    body = _chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0)) + _chunk(b"IDAT", zlib.compress(raw))
    if pad:
        body += _chunk(b"tEXt", b"k\x00" + b"x" * pad)
    return b"\x89PNG\r\n\x1a\n" + body + _chunk(b"IEND", b"")


def make_jpg(pad=0):
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + b"\x11" * (120 + pad) + b"\xff\xd9"


def make_webp():
    payload = b"VP8 " + struct.pack("<I", 120) + b"\x00" * 120
    return b"RIFF" + struct.pack("<I", 4 + len(payload)) + b"WEBP" + payload


GOOD = {"png": (make_png, "image/png"), "jpg": (make_jpg, "image/jpeg"), "webp": (make_webp, "image/webp")}


@pytest.fixture()
def uploads_dir(flask_app, tmp_path):
    old = flask_app.config["UPLOAD_FOLDER"]
    flask_app.config["UPLOAD_FOLDER"] = str(tmp_path)
    yield tmp_path
    flask_app.config["UPLOAD_FOLDER"] = old


@pytest.fixture()
def admin(client):
    sign_in(client)
    page = client.get("/admin")
    assert page.status_code == 200
    return re.search(r'name="csrf-token" content="([^"]+)"', page.get_data(as_text=True)).group(1)


def files(client, url, items, token=None, field="images"):
    data = {field: [(io.BytesIO(b), name, mime) for name, b, mime in items]}
    h = {"X-CSRFToken": token} if token else {}
    return client.post(url, data=data, headers=h, content_type="multipart/form-data")


def listing(d):
    return sorted(os.listdir(d))


# ---------------------------------------------------------------- access control and CSRF
@pytest.mark.parametrize("url,field", [("/api/upload", "image"), ("/api/upload-multiple", "images")])
def test_anonymous_cannot_upload_even_with_any_token(client, uploads_dir, url, field):
    r = files(client, url, [("a.png", make_png(), "image/png")], field=field)
    assert r.status_code == 401
    r = files(client, url, [("a.png", make_png(), "image/png")], token="forged", field=field)
    assert r.status_code == 401
    assert listing(uploads_dir) == []


@pytest.mark.parametrize("url,field", [("/api/upload", "image"), ("/api/upload-multiple", "images")])
def test_admin_without_or_with_wrong_csrf_token_is_rejected(client, admin, uploads_dir, url, field):
    assert files(client, url, [("a.png", make_png(), "image/png")], field=field).status_code == 400
    assert files(client, url, [("a.png", make_png(), "image/png")], token="wrong", field=field).status_code == 400
    assert listing(uploads_dir) == []


# ---------------------------------------------------------------- happy paths / compatibility
@pytest.mark.parametrize("ext", ["png", "jpg", "webp"])
def test_valid_images_are_accepted_single_and_multiple(client, admin, uploads_dir, ext):
    make, mime = GOOD[ext]
    r = files(client, "/api/upload", [(f"photo.{ext}", make(), mime)], admin, field="image")
    assert r.status_code == 200
    name = r.get_json()["url"].rsplit("/", 1)[-1]
    assert re.fullmatch(r"[0-9a-f]{32}\." + ext, name) and (uploads_dir / name).read_bytes() == make()
    r = files(client, "/api/upload-multiple", [(f"p{i}.{ext}", make(), mime) for i in range(3)], admin)
    assert r.status_code == 200 and len(r.get_json()["urls"]) == 3


def test_cropped_blob_from_the_dashboard_still_works(client, admin, uploads_dir):
    r = files(client, "/api/upload-multiple", [("cropped_1700000000.jpg", make_jpg(), "image/jpeg")], admin)
    assert r.status_code == 200 and r.get_json()["urls"][0].startswith("/static/uploads/")


def test_empty_request_keeps_legacy_shape(client, admin, uploads_dir):
    r = client.post("/api/upload-multiple", data={}, headers={"X-CSRFToken": admin})
    assert r.status_code == 200 and r.get_json() == {"urls": []}


# ---------------------------------------------------------------- forged / invalid files
@pytest.mark.parametrize("name,body,mime", [
    ("evil.jpg", b"<html><script>alert(1)</script></html>" + b" " * 200, "image/jpeg"),      # html named jpg
    ("shell.php", b"<?php system($_GET[0]); ?>" + b" " * 200, "application/x-php"),
    ("logo.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><script>1</script></svg>' + b" " * 200, "image/svg+xml"),
    ("anim.gif", b"GIF89a" + b"\x00" * 200, "image/gif"),
    ("noext", make_png(), "application/octet-stream"),
    ("tiny.png", b"\x89PNG\r\n\x1a\n", "image/png"),
    ("empty.jpg", b"", "image/jpeg"),
    ("trunc.png", make_png()[:60] + b"\x00" * 80, "image/png"),                                # cut before IEND
    ("fake.webp", b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 200, "image/webp"),                   # RIFF/WEBP without VP8 chunk
])
def test_forged_and_unsupported_files_are_rejected(client, admin, uploads_dir, name, body, mime):
    for url, field in (("/api/upload", "image"), ("/api/upload-multiple", "images")):
        r = files(client, url, [(name, body, mime)], admin, field=field)
        assert r.status_code in (400, 415), (url, r.status_code)
        assert "error" in r.get_json()
    assert listing(uploads_dir) == []


def test_content_and_declared_mime_must_agree(client, admin, uploads_dir):
    r = files(client, "/api/upload", [("a.jpg", make_png(), "image/jpeg")], admin, field="image")
    assert r.status_code == 415
    assert listing(uploads_dir) == []


def test_extension_is_never_trusted(client, admin, uploads_dir):
    r = files(client, "/api/upload", [("real_png.exe", make_png(), "image/png")], admin, field="image")
    assert r.status_code == 200 and r.get_json()["url"].endswith(".png")


# ---------------------------------------------------------------- path traversal / names
@pytest.mark.parametrize("evil", ["../../app.py", "..\\..\\app.py", "/etc/passwd", "a/../../b.png", "x.png\x00.php", "con.png"])
def test_client_file_names_never_reach_the_filesystem(client, admin, uploads_dir, evil):
    before = open(os.path.join(shop.app.root_path, "app.py"), "rb").read()
    r = files(client, "/api/upload-multiple", [(evil, make_png(), "image/png")], admin)
    assert r.status_code == 200
    (name,) = listing(uploads_dir)
    assert re.fullmatch(r"[0-9a-f]{32}\.png", name)
    assert open(os.path.join(shop.app.root_path, "app.py"), "rb").read() == before


def test_store_image_refuses_unknown_extensions_and_escapes(uploads_dir):
    with pytest.raises(up.UploadError):
        up.store_image(str(uploads_dir), "php", b"x")
    with pytest.raises(up.UploadError):
        up.store_image(str(uploads_dir), "../x", b"x")


# ---------------------------------------------------------------- limits
def test_oversized_file_is_rejected_and_nothing_is_written(client, admin, uploads_dir):
    big = make_png(pad=up.MAX_FILE_BYTES)
    assert len(big) > up.MAX_FILE_BYTES
    for url, field in (("/api/upload", "image"), ("/api/upload-multiple", "images")):
        r = files(client, url, [("big.png", big, "image/png")], admin, field=field)
        assert r.status_code == 413
    assert listing(uploads_dir) == []


def test_file_at_the_limit_is_accepted(client, admin, uploads_dir):
    body = make_png(pad=up.MAX_FILE_BYTES - len(make_png()) - 12 - 2)
    assert len(body) <= up.MAX_FILE_BYTES
    assert files(client, "/api/upload", [("edge.png", body, "image/png")], admin, field="image").status_code == 200


def test_too_many_files_rejected_without_partial_write(client, admin, uploads_dir):
    items = [(f"p{i}.png", make_png(), "image/png") for i in range(up.MAX_FILES_PER_REQUEST + 1)]
    r = files(client, "/api/upload-multiple", items, admin)
    assert r.status_code == 400 and listing(uploads_dir) == []
    ok = files(client, "/api/upload-multiple", items[:up.MAX_FILES_PER_REQUEST], admin)
    assert ok.status_code == 200 and len(ok.get_json()["urls"]) == up.MAX_FILES_PER_REQUEST


def test_one_bad_file_rejects_the_whole_batch(client, admin, uploads_dir):
    r = files(client, "/api/upload-multiple", [("ok.png", make_png(), "image/png"), ("bad.jpg", b"not an image" * 20, "image/jpeg")], admin)
    assert r.status_code == 400 and listing(uploads_dir) == []


def test_request_body_cap_is_configured(flask_app):
    assert flask_app.config["MAX_CONTENT_LENGTH"] >= up.MAX_FILES_PER_REQUEST * up.MAX_FILE_BYTES


# ---------------------------------------------------------------- new admin panel upload is unaffected
def test_new_admin_photo_upload_still_works(client, admin, uploads_dir, flask_app):
    from catalog.cli import run_seed
    with flask_app.app_context():
        run_seed(shop.db, shop.Category, shop.catalog_models, True)
        cat = shop.Category.query.filter(shop.Category.parent_id.isnot(None)).first()
        p = shop.Product(name="UP test", price=100, category_id=cat.id, brand="Clever")
        shop.db.session.add(p)
        shop.db.session.commit()
        pid = p.id
    page = client.get("/admin/catalog/").get_data(as_text=True)
    token = re.search(r'name="csrf-token" content="([^"]+)"', page).group(1)
    r = files(client, f"/admin/catalog/api/products/{pid}/images", [("a.png", make_png(), "image/png")], token)
    assert r.status_code in (200, 201), r.get_data(as_text=True)[:200]


# ---------------------------------------------------------------- remote image savers validate content too
def test_proxy_image_validates_downloaded_bytes(client, admin, uploads_dir, monkeypatch):
    import safe_http                                       # 2F: downloads go through the SSRF-safe client
    answer = lambda body: lambda url, *a, **k: safe_http._Response(200, {"content-type": "image/jpeg"}, body, url)
    post = lambda: client.post("/api/proxy-image", json={"url": "https://example.test/a.jpg"}, headers={"X-CSRFToken": admin})
    monkeypatch.setattr(safe_http, "fetch", answer(b"<html>nope</html>" * 20))
    assert post().status_code == 400 and listing(uploads_dir) == []
    monkeypatch.setattr(safe_http, "fetch", answer(make_png()))
    r = post()
    assert r.status_code == 200 and r.get_json()["url"].endswith(".png")
    monkeypatch.setattr(safe_http, "fetch", answer(make_png(pad=up.MAX_FILE_BYTES)))
    assert post().status_code == 413


# ---------------------------------------------------------------- old admin notice
def test_old_admin_shows_variants_notice_and_csrf_meta(client, admin):
    html = client.get("/admin").get_data(as_text=True)
    assert html.count("variants-notice") >= 3
    assert "виключно через нову панель" in html and "/admin/catalog/" in html
    assert "X-CSRFToken" in html
