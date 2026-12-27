"""Tests for the companion media host."""

import io
import os
import shutil
import subprocess
import time

import pytest
from PIL import Image
from starlette.testclient import TestClient

import media_server.app as media_app
from media_server.app import (
    MAX_IMAGE_BYTES,
    create_public_app,
    create_upload_app,
    delete_expired,
)

TOKEN = "t" * 32
AUTH = {"Authorization": f"Bearer {TOKEN}"}
VIDEO = b"\0\0\0\x18ftypmp42" + b"x" * 100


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
        (b"x" * (MAX_IMAGE_BYTES + 1), 413),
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


def test_video_is_converted_and_served_with_ranges(clients, tmp_path, monkeypatch):
    public, upload = clients

    def convert(source, target):
        assert source.read_bytes() == VIDEO
        target.write_bytes(b"converted")

    monkeypatch.setattr(media_app, "convert_video", convert)
    monkeypatch.setattr(media_app, "probe_video", lambda path: (1080, 1920, 12.04))
    response = upload.post("/upload", content=VIDEO, headers=AUTH)

    body = response.json()
    assert response.status_code == 201
    assert body["url"].endswith(".mp4")
    assert (body["type"], body["seconds"], body["reel_problems"]) == ("video", 12.0, [])
    result = public.get("/" + body["name"], headers={"Range": "bytes=0-3"})
    assert (result.status_code, result.content) == (206, b"conv")
    assert result.headers["content-type"] == "video/mp4"
    assert [p.name for p in tmp_path.iterdir()] == [body["name"]]


def test_failed_conversion_leaves_nothing_behind(clients, tmp_path, monkeypatch):
    _, upload = clients

    def convert(source, target):
        target.write_bytes(b"half")
        raise media_app.BadMedia("broken")

    monkeypatch.setattr(media_app, "convert_video", convert)
    response = upload.post("/upload", content=VIDEO, headers=AUTH)
    assert (response.status_code, response.json()) == (400, {"error": "broken"})
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "video,count",
    [
        ((1080, 1920, 30), 0),
        ((1920, 1080, 30), 1),
        ((360, 640, 30), 1),
        ((1080, 1920, 2), 1),
        ((1080, 1920, 91), 1),
    ],
)
def test_reel_problems(video, count):
    assert len(media_app.reel_problems(*video)) == count


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_real_conversion(clients, tmp_path):
    _, upload = clients
    source = tmp_path / "source.mov"
    subprocess.run(
        [
            *("ffmpeg", "-v", "error", "-f", "lavfi", "-i"),
            "testsrc2=size=1081x1923:rate=50:duration=4",
            *("-f", "lavfi", "-i", "sine=duration=4", "-c:v", "libx264"),
            *("-pix_fmt", "yuv444p", "-metadata", "location=+50.0+019.9/"),
            str(source),
        ],
        check=True,
    )
    response = upload.post("/upload", content=source.read_bytes(), headers=AUTH)
    body = response.json()
    assert response.status_code == 201, body
    assert (body["width"], body["height"], body["reel_problems"]) == (1080, 1922, [])

    data = (tmp_path / body["name"]).read_bytes()
    assert data.index(b"moov") < data.index(b"mdat")
    assert b"elst" not in data and b"+50.0" not in data


def _form(*contents):
    return [("files", (f"{n}.png", data)) for n, data in enumerate(contents, 1)]


def test_batch_keeps_order(clients, tmp_path):
    public, upload = clients
    sizes = [(100, 100), (200, 200), (300, 300)]
    files = _form(*(_image(size=size) for size in sizes))
    response = upload.post("/upload", files=files, headers=AUTH)

    assert response.status_code == 201
    saved = response.json()["files"]
    assert [f["source"] for f in saved] == ["1.png", "2.png", "3.png"]
    assert [(f["width"], f["height"]) for f in saved] == sizes
    assert all(public.get("/" + f["name"]).status_code == 200 for f in saved)
    assert len(list(tmp_path.iterdir())) == 3


@pytest.mark.parametrize(
    "bad,status", [(b"not an image", 400), (b"x" * (MAX_IMAGE_BYTES + 1), 413)]
)
def test_batch_saves_nothing_if_one_file_is_bad(clients, tmp_path, bad, status):
    _, upload = clients
    response = upload.post("/upload", files=_form(_image(), bad), headers=AUTH)
    assert response.status_code == status
    assert response.json()["error"].startswith("2.png: ")
    assert not list(tmp_path.iterdir())


def test_batch_limits_and_auth(clients, tmp_path, monkeypatch):
    _, upload = clients
    files = _form(*[_image(size=(10, 10))] * 11)
    assert upload.post("/upload", files=files, headers=AUTH).status_code == 400
    assert upload.post("/upload", files=files[:2]).status_code == 401
    monkeypatch.setattr(media_app, "MAX_VIDEO_BYTES", 50)
    assert upload.post("/upload", files=files[:2], headers=AUTH).status_code == 413
    assert not list(tmp_path.iterdir())
