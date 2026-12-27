"""Tests for previews of the Instagram publish tools and for upload_media."""

import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams, ListToolsRequest
from starlette.testclient import TestClient

import media_server.app as media_app
import src.instagram_client as client_module
import src.instagram_mcp_server as server_module
from src.config import reload_settings
from src.instagram_client import InstagramClient
from src.media_upload import create_upload_key
from src.models.instagram_models import PublishMediaResponse

TOKEN = "t" * 32
UPLOAD_URL = "http://192.0.2.1:8003"
ENV = {
    "INSTAGRAM_AUTH_MODE": "facebook_login",
    "INSTAGRAM_ACCESS_TOKEN": "ig-token",
    "FACEBOOK_APP_ID": "1",
    "FACEBOOK_APP_SECRET": "app-secret",
    "MEDIA_UPLOAD_TOKEN": TOKEN,
    "MEDIA_UPLOAD_URL": UPLOAD_URL,
}
IMAGE = "https://example.com/a.jpg"
VIDEO = "https://example.com/a.mp4"
CAROUSEL = {
    "items": [{"type": "IMAGE", "url": IMAGE}, {"type": "VIDEO", "url": VIDEO}],
    "caption": "Hi",
}
PUBLISH_CALLS = [
    ("publish_media", {"image_url": IMAGE}),
    ("publish_media", {"video_url": VIDEO}),
    ("publish_reel", {"video_url": VIDEO}),
    ("publish_story", {"image_url": IMAGE}),
    ("publish_carousel", CAROUSEL),
]


async def _head(url, **_):
    kind = "video/mp4" if url.endswith(".mp4") else "image/jpeg"
    return MagicMock(status_code=200, headers={"content-type": kind})


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(client_module, "assert_safe_outbound_url", lambda url, **_: url)
    with patch.dict(os.environ, ENV):
        reload_settings()
        client = InstagramClient()
        client.client = MagicMock(head=AsyncMock(side_effect=_head), post=AsyncMock())
        client._validate_image_aspect_ratio = AsyncMock()
        client.get_profile_info = AsyncMock(return_value=MagicMock(username="shop"))
        for name in server_module.INSTAGRAM_PUBLISH_REQUESTS:
            response = PublishMediaResponse(id="m1", status="published")
            setattr(client, name, AsyncMock(return_value=response))
        yield client


async def _request(client, request):
    with patch.object(server_module, "instagram_client", client):
        server = server_module.InstagramMCPServer()
        return (await server.server.request_handlers[type(request)](request)).root


async def _call(client, name, arguments):
    params = CallToolRequestParams(name=name, arguments=arguments)
    request = CallToolRequest(method="tools/call", params=params)
    return json.loads((await _request(client, request)).content[0].text)


@pytest.mark.asyncio
@pytest.mark.parametrize("name,arguments", PUBLISH_CALLS)
async def test_nothing_is_published_without_confirm(client, name, arguments):
    result = await _call(client, name, arguments)
    assert result["data"]["status"] == "preview_not_published"
    assert result["data"]["account"] == "shop"
    getattr(client, name).assert_not_awaited()
    client.client.post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("name,arguments", PUBLISH_CALLS)
async def test_confirm_publishes(client, name, arguments):
    result = await _call(client, name, {**arguments, "confirm": True})
    assert result["data"]["id"] == "m1"
    getattr(client, name).assert_awaited_once()


@pytest.mark.asyncio
async def test_preview_names_the_broken_carousel_item(client):
    items = [{"type": "IMAGE", "url": IMAGE}, {"type": "IMAGE", "url": VIDEO}]
    result = await _call(client, "publish_carousel", {"items": items})
    assert result["success"] is False
    assert "Carousel item 2" in result["error"]


@pytest.mark.asyncio
async def test_every_publish_tool_documents_confirm(client):
    tools = (await _request(client, ListToolsRequest(method="tools/list"))).tools
    publishing = [t for t in tools if t.name.startswith("publish_")]
    assert len(publishing) == 6
    for tool in publishing:
        assert "confirm" in tool.inputSchema["properties"], tool.name
        assert "confirm=true" in tool.description, tool.name


@pytest.fixture
def upload(tmp_path):
    app = media_app.create_upload_app(tmp_path, TOKEN, "https://img.example", 30)
    return TestClient(app)


def _image():
    from tests.test_media_server import _image

    return _image(size=(20, 20))


def _bearer(key):
    return {"Authorization": f"Bearer {key}"}


@pytest.mark.asyncio
async def test_upload_media_key_works_once_and_hides_the_token(client, upload):
    result = await _call(client, "upload_media", {})
    data = result["data"]
    assert TOKEN not in json.dumps(result)
    assert data["upload_url"] == f"{UPLOAD_URL}/upload"
    assert data["upload_key"] in data["command"]

    auth = _bearer(data["upload_key"])
    # A rejected file does not use up the key.
    assert upload.post("/upload", content=b"bad", headers=auth).status_code == 400
    stored = upload.post("/upload", content=_image(), headers=auth)
    assert stored.status_code == 201
    assert upload.post("/upload", content=_image(), headers=auth).status_code == 401
    # The key cannot delete, not even its own file.
    name = stored.json()["name"]
    assert upload.delete(f"/{name}", headers=auth).status_code == 401


def test_expired_and_forged_keys_are_rejected(upload):
    good = create_upload_key(TOKEN)
    prefix, expires, rest = good.split(".", 2)
    bad = [
        create_upload_key(TOKEN, ttl_seconds=-1),
        create_upload_key("x" * 32),
        f"{prefix}.{int(expires) + 9999}.{rest}",
        good[:-1],
        "once",
        "",
    ]
    for key in bad:
        response = upload.post("/upload", content=_image(), headers=_bearer(key))
        assert response.status_code == 401, key


@pytest.mark.asyncio
async def test_upload_media_explains_missing_settings(client):
    client.settings.media_upload_token = None
    result = await _call(client, "upload_media", {})
    assert result["success"] is False
    assert "MEDIA_UPLOAD_TOKEN" in result["error"]
