"""Tests for Facebook Page publishing and cross-posting."""

import json
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams
from pydantic import ValidationError

import src.instagram_mcp_server as server_module
from src.config import reload_settings
from src.instagram_client import InstagramAPIError, InstagramClient
from src.models.instagram_models import (
    CrossPostRequest,
    PublishMediaResponse,
    PublishPagePostRequest,
)

ENV = {
    "INSTAGRAM_AUTH_MODE": "facebook_login",
    "INSTAGRAM_ACCESS_TOKEN": "ig-token",
    "INSTAGRAM_BUSINESS_ACCOUNT_ID": "ig1",
    "INSTAGRAM_API_VERSION": "v27.0",
    "FACEBOOK_APP_ID": "1",
    "FACEBOOK_APP_SECRET": "app-secret",
    "FACEBOOK_PAGE_ID": "page1",
    "FACEBOOK_PAGE_ACCESS_TOKEN": "system-token",
}
IMAGE = "https://example.com/a.jpg"


@pytest.fixture
def client():
    """Client whose HTTP layer resolves the Page and accepts posts."""
    with patch.dict(os.environ, ENV):
        reload_settings()
        client = InstagramClient()
        client.client = MagicMock()
        client.client.get = AsyncMock(
            return_value=_response(
                {"id": "page1", "name": "Shop", "access_token": "page-token"}
            )
        )
        client.client.post = AsyncMock(
            return_value=_response({"id": "photo1", "post_id": "page1_9"})
        )
        client._validate_image_aspect_ratio = AsyncMock()
        yield client


def _response(body):
    response = MagicMock(status_code=200)
    response.json.return_value = body
    return response


def _soon(**delta):
    return datetime.now(timezone.utc) + timedelta(**delta)


@pytest.mark.asyncio
async def test_text_post_uses_exchanged_page_token(client):
    result = await client.publish_page_post(PublishPagePostRequest(message="Hi"))

    assert client.client.get.call_args.kwargs["params"]["access_token"] == (
        "system-token"
    )
    call = client.client.post.call_args
    assert call.args[0] == "https://graph.facebook.com/v27.0/page1/feed"
    assert call.kwargs["params"] == {"access_token": "page-token"}
    assert call.kwargs["json"] == {"message": "Hi"}
    assert (result.id, result.status) == ("page1_9", "published")


@pytest.mark.asyncio
async def test_image_post_goes_to_photos(client):
    await client.publish_page_post(
        PublishPagePostRequest(message="Hi", image_url=IMAGE)
    )

    call = client.client.post.call_args
    assert call.args[0].endswith("/page1/photos")
    assert call.kwargs["json"] == {"url": IMAGE, "published": True, "caption": "Hi"}


@pytest.mark.asyncio
async def test_scheduled_image_is_never_published_immediately(client):
    when = _soon(days=1)
    result = await client.publish_page_post(
        PublishPagePostRequest(image_url=IMAGE, scheduled_publish_time=when)
    )

    upload, post = client.client.post.call_args_list
    assert upload.kwargs["json"]["published"] is False
    assert post.args[0].endswith("/page1/feed")
    assert post.kwargs["json"] == {
        "published": False,
        "scheduled_publish_time": int(when.timestamp()),
        "unpublished_content_type": "SCHEDULED",
        "attached_media": [{"media_fbid": "photo1"}],
    }
    assert result.status == "scheduled"


@pytest.mark.asyncio
async def test_missing_page_config_and_missing_page_token(client):
    client.client.get.return_value = _response({"id": "page1"})
    with pytest.raises(InstagramAPIError, match="no Page access token"):
        await client.get_facebook_page()

    client.settings.facebook_page_access_token = None
    with pytest.raises(InstagramAPIError, match="not configured"):
        await client.get_facebook_page()


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"message": "  "},
        {"link": "https://example.com", "image_url": IMAGE},
        {"message": "x", "scheduled_publish_time": datetime(2099, 1, 1)},
        {"message": "x", "scheduled_publish_time": _soon(minutes=1)},
        {"message": "x", "scheduled_publish_time": _soon(days=40)},
    ],
)
def test_invalid_page_posts(kwargs):
    with pytest.raises(ValidationError):
        PublishPagePostRequest(**kwargs)


@pytest.mark.asyncio
async def test_cross_post_reports_partial_failure(client):
    client.publish_media = AsyncMock(
        return_value=PublishMediaResponse(id="m1", status="published")
    )
    client.publish_page_post = AsyncMock(side_effect=InstagramAPIError("nope"))

    result = await client.cross_post(CrossPostRequest(image_url=IMAGE, caption="Hi"))

    assert result["instagram"]["success"] is True
    assert result["facebook"] == {"success": False, "error": "nope"}


@pytest.mark.asyncio
async def test_cross_post_publishes_nothing_when_page_is_unavailable(client):
    client.client.get.return_value = _response({"id": "page1"})
    client.publish_media = AsyncMock()

    with pytest.raises(InstagramAPIError):
        await client.cross_post(CrossPostRequest(image_url=IMAGE, caption="Hi"))
    client.publish_media.assert_not_awaited()


async def _call(client, name, arguments):
    server = server_module.InstagramMCPServer()
    with patch.object(server_module, "instagram_client", client):
        result = await server.server.request_handlers[CallToolRequest](
            CallToolRequest(
                method="tools/call",
                params=CallToolRequestParams(name=name, arguments=arguments),
            )
        )
    return json.loads(result.root.content[0].text)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,arguments",
    [
        ("publish_facebook_post", {"message": "Hi"}),
        ("cross_post", {"image_url": IMAGE, "caption": "Hi"}),
    ],
)
async def test_tools_only_preview_without_confirm(client, name, arguments):
    result = await _call(client, name, arguments)

    assert result["success"] is True
    assert result["data"]["status"] == "preview_not_published"
    assert result["data"]["page"] == {"id": "page1", "name": "Shop"}
    assert "token" not in json.dumps(result)
    client.client.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_tool_publishes_with_confirm(client):
    result = await _call(
        client, "publish_facebook_post", {"message": "Hi", "confirm": True}
    )

    assert result["data"]["status"] == "published"
    client.client.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_previews_then_deletes_with_confirm(client):
    client._facebook_page = {
        "id": "page1",
        "name": "Shop",
        "access_token": "page-token",
    }
    client.client.get.return_value = _response({"id": "page1_9", "message": "Hi"})
    client.client.delete = AsyncMock(return_value=_response({"success": True}))

    result = await _call(client, "delete_facebook_post", {"post_id": "page1_9"})
    assert result["data"] == {
        "status": "preview_not_deleted",
        "post": {"id": "page1_9", "message": "Hi"},
    }
    client.client.delete.assert_not_awaited()

    result = await _call(
        client, "delete_facebook_post", {"post_id": "page1_9", "confirm": True}
    )
    assert result["data"]["status"] == "deleted"
    call = client.client.delete.call_args
    assert call.args[0] == "https://graph.facebook.com/v27.0/page1_9"
    assert call.kwargs["params"] == {"access_token": "page-token"}


@pytest.mark.asyncio
@pytest.mark.parametrize("post_id", ["page1", "other_9", "page10_9"])
async def test_delete_rejects_ids_outside_the_page(client, post_id):
    client.client.delete = AsyncMock()

    result = await _call(
        client, "delete_facebook_post", {"post_id": post_id, "confirm": True}
    )

    assert result["success"] is False
    client.client.delete.assert_not_awaited()
