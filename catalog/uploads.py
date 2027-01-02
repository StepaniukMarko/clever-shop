"""Shared, strict image-upload validation (Phase 2C). Used by the legacy /api/upload* endpoints and the remote-image savers.

Accepted: JPEG, PNG, WEBP only. The format is decided from the file's magic bytes; the client-declared MIME type must agree
with it and the client file name is never used for storage (random UUID name, extension from the detected format)."""
import os
import uuid

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_FILES_PER_REQUEST = 8
MIN_FILE_BYTES = 60  # smallest valid PNG is ~67 bytes
ALLOWED_MIME = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


class UploadError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status


def detect_format(data):
    """-> 'jpg' | 'png' | 'webp' | None, from content only, with light structural checks (truncated/forged headers)."""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg" if b"\xff\xd9" in data[-2048:] else None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png" if data[12:16] == b"IHDR" and b"IEND" in data[-64:] else None
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and data[12:16] in (b"VP8 ", b"VP8L", b"VP8X"):
        riff = int.from_bytes(data[4:8], "little") + 8
        return "webp" if riff <= len(data) + 1 else None
    return None


def validate_image_bytes(data, declared_mime=None):
    """Return the safe extension or raise UploadError. declared_mime=None skips the MIME agreement check (remote downloads)."""
    if len(data) > MAX_FILE_BYTES:
        raise UploadError("Файл більший за 8 МБ", 413)
    if len(data) < MIN_FILE_BYTES:
        raise UploadError("Файл порожній або пошкоджений")
    ext = detect_format(data)
    if not ext:
        raise UploadError("Дозволені лише справжні зображення JPEG, PNG або WebP")
    if declared_mime is not None:
        declared = ALLOWED_MIME.get((declared_mime or "").split(";")[0].strip().lower())
        if declared is None:
            raise UploadError("Непідтримуваний тип файлу (дозволено image/jpeg, image/png, image/webp)", 415)
        if declared != ext:
            raise UploadError("Тип файлу не збігається з його вмістом", 415)
    return ext


def read_upload(file_storage):
    """Read at most MAX+1 bytes from a werkzeug FileStorage and validate. -> (ext, data)"""
    data = file_storage.read(MAX_FILE_BYTES + 1)
    return validate_image_bytes(data, file_storage.mimetype), data


def store_image(folder, ext, data):
    """Write under a random name inside `folder`; the resolved path must stay inside it. -> stored file name"""
    if ext not in ("jpg", "png", "webp"):
        raise UploadError("Недозволений формат")
    name = uuid.uuid4().hex + "." + ext
    root = os.path.realpath(folder)
    path = os.path.realpath(os.path.join(root, name))
    if os.path.dirname(path) != root:
        raise UploadError("Некоректний шлях", 400)
    with open(path, "wb") as fh:
        fh.write(data)
    return name
