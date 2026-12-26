"""Tests for the companion image host."""

import io
import os
import time

import pytest
from PIL import Image
from starlette.testclient import TestClient

from media_server.app import (
    MAX_UPLOAD_BYTES,
    create_public_app,
    create_upload_app,
    delete_expired,
)

TOKEN = "t" * 32
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def clients(tmp_path):
    upload = create_upload_app(tmp_path, TOKEN, "https://img.example", 30)
    return TestClient(create_public_app(tmp_path)), TestClient(upload)


def _image(fmt="PNG", size=(1080, 1350), mode="RGB", color="red", **options):
    output = io.BytesIO()
    Image.new(mode, size, color).save(output, fmt, **options)
    return output.getvalue()


def _stored(public, response):
    result = public.get("/" + response.json()["name"])
    assert result.status_code == 200
    assert result.headers["content-type"] == "image/jpeg"
    return Image.open(io.BytesIO(result.content))


def test_upload_is_served_publicly_and_deletable(clients):
    public, upload = clients
    response = upload.post("/upload", content=_image(), headers=AUTH)

    assert response.status_code == 201
    body = response.json()
    assert body["url"] == f"https://img.example/{body['name']}"
    image = _stored(public, response)
    assert (image.format, image.size) == ("JPEG", (1080, 1350))

    assert upload.delete("/" + body["name"], headers=AUTH).status_code == 200
    assert public.get("/" + body["name"]).status_code == 404


def test_transparency_becomes_white(clients):
    public, upload = clients
    data = _image(mode="RGBA", color=(0, 0, 0, 0))
    image = _stored(public, upload.post("/upload", content=data, headers=AUTH))
    assert image.getpixel((5, 5)) == (255, 255, 255)


def test_exif_is_applied_then_removed(clients):
    public, upload = clients
    exif = Image.Exif()
    exif[0x0112] = 6  # rotated 90 degrees
    exif[0x010F] = "SecretCam"
    data = _image("JPEG", size=(200, 100), exif=exif)
    image = _stored(public, upload.post("/upload", content=data, headers=AUTH))
    assert image.size == (100, 200)
    assert not image.getexif()


def test_wide_image_is_scaled_down(clients):
    _, upload = clients
    response = upload.post("/upload", content=_image(size=(3000, 3000)), headers=AUTH)
    assert (response.json()["width"], response.json()["height"]) == (1440, 1440)


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}])
def test_upload_and_delete_need_the_token(clients, tmp_path, headers):
    _, upload = clients
    assert upload.post("/upload", content=_image(), headers=headers).status_code == 401
    assert upload.delete("/x.jpg", headers=headers).status_code == 401
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "data,status",
    [
        (b"", 400),
        (b"<svg xmlns='http://www.w3.org/2000/svg'/>", 400),
        (_image("GIF"), 400),
        (_image()[:200], 400),
        (b"x" * (MAX_UPLOAD_BYTES + 1), 413),
    ],
)
def test_bad_uploads_are_rejected(clients, tmp_path, data, status):
    _, upload = clients
    assert upload.post("/upload", content=data, headers=AUTH).status_code == status
    assert not list(tmp_path.iterdir())


def test_public_app_is_read_only_and_does_not_leak_files(clients, tmp_path):
    public, _ = clients
    (tmp_path / "secret.txt").write_text("secret")
    for path in ("/", "/secret.txt", "/..%2fsecret.txt", "/%2e%2e/secret.txt"):
        assert public.get(path).status_code == 404
    assert public.post("/upload", content=_image(), headers=AUTH).status_code == 405
    assert public.delete("/secret.txt", headers=AUTH).status_code == 405


def test_only_expired_images_are_deleted(tmp_path):
    old, new = tmp_path / "old.jpg", tmp_path / "new.jpg"
    old.touch()
    new.touch()
    os.utime(old, (time.time() - 31 * 86400,) * 2)
    delete_expired(tmp_path, 0)
    assert old.exists()
    delete_expired(tmp_path, 30)
    assert not old.exists() and new.exists()
