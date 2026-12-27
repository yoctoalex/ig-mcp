"""Tests for Facebook Page publishing and cross-posting."""

import json
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams
from pydantic import ValidationError

import src.instagram_client as client_module
import src.instagram_mcp_server as server_module
from src.config import reload_settings
from src.instagram_client import InstagramAPIError, InstagramClient
from src.models.instagram_models import (
    CrossPostRequest,
    PublishMediaResponse,
    PublishPagePostRequest,
    PublishPageReelRequest,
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
VIDEO = "https://example.com/a.mp4"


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


PAGE = {"id": "page1", "name": "Shop", "access_token": "page-token"}
UPLOAD_URL = "https://rupload.facebook.com/video-upload/777"
UPLOADED = {"status": {"uploading_phase": {"status": "complete"}}}


def _publishing(status):
    return {"status": {"publishing_phase": {"publish_status": status}}}


@pytest.fixture
def reel_client(client, monkeypatch):
    """Client ready to publish a Reel; tests adjust the responses."""
    monkeypatch.setattr(client_module, "PAGE_REEL_POLL_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(client_module, "assert_safe_outbound_url", lambda url, **_: url)
    client._facebook_page = PAGE
    client.client.head = AsyncMock(
        return_value=MagicMock(status_code=200, headers={"content-type": "video/mp4"})
    )
    client.client.post.side_effect = [
        _response({"video_id": "777", "upload_url": UPLOAD_URL}),
        _response({"success": True}),
        _response({"success": True}),
    ]
    client.client.get.side_effect = [
        _response(UPLOADED),
        _response(_publishing("not_published")),
        _response(_publishing("published")),
    ]
    return client


@pytest.mark.asyncio
async def test_reel_is_uploaded_then_published(reel_client):
    result = await reel_client.publish_page_reel(
        PublishPageReelRequest(video_url=VIDEO, description="Hi")
    )

    start, upload, finish = reel_client.client.post.call_args_list
    assert start.args[0] == "https://graph.facebook.com/v27.0/page1/video_reels"
    assert start.kwargs["json"] == {"upload_phase": "start"}
    assert upload.args[0] == UPLOAD_URL
    assert upload.kwargs["headers"] == {
        "Authorization": "OAuth page-token",
        "file_url": VIDEO,
    }
    assert finish.kwargs["json"] == {
        "upload_phase": "finish",
        "video_id": "777",
        "video_state": "PUBLISHED",
        "description": "Hi",
    }
    assert (result.id, result.status) == ("777", "published")


@pytest.mark.asyncio
async def test_scheduled_reel(reel_client):
    when = _soon(days=2)
    reel_client.client.get.side_effect = [
        _response(UPLOADED),
        _response(_publishing("scheduled")),
    ]
    result = await reel_client.publish_page_reel(
        PublishPageReelRequest(video_url=VIDEO, scheduled_publish_time=when)
    )

    finish = reel_client.client.post.call_args.kwargs["json"]
    assert finish["video_state"] == "SCHEDULED"
    assert finish["scheduled_publish_time"] == int(when.timestamp())
    assert result.status == "scheduled"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url", ["https://evil.example/video-upload/777", "http://rupload.facebook.com/7"]
)
async def test_page_token_is_only_sent_to_meta(reel_client, url):
    reel_client.client.post.side_effect = [
        _response({"video_id": "777", "upload_url": url})
    ]
    with pytest.raises(InstagramAPIError, match="valid upload session"):
        await reel_client.publish_page_reel(PublishPageReelRequest(video_url=VIDEO))
    assert reel_client.client.post.await_count == 1


@pytest.mark.asyncio
async def test_failed_upload_is_not_published(reel_client):
    reel_client.client.post.side_effect = [
        _response({"video_id": "777", "upload_url": UPLOAD_URL}),
        _response({"debug_info": {"message": "bad file"}}),
    ]
    with pytest.raises(InstagramAPIError, match="bad file"):
        await reel_client.publish_page_reel(PublishPageReelRequest(video_url=VIDEO))
    assert reel_client.client.post.await_count == 2


@pytest.mark.asyncio
async def test_rejected_reel_raises(reel_client):
    failed = {
        "status": {
            "processing_phase": {"status": "error", "error": {"message": "ratio"}}
        }
    }
    reel_client.client.get.side_effect = [_response(UPLOADED), _response(failed)]
    with pytest.raises(InstagramAPIError, match="ratio"):
        await reel_client.publish_page_reel(PublishPageReelRequest(video_url=VIDEO))


@pytest.mark.asyncio
async def test_status_check_error_after_publishing_is_not_a_failure(reel_client):
    error = {"error": {"message": "temporary", "code": 2}}
    reel_client.client.get.side_effect = [_response(UPLOADED), _response(error)]
    result = await reel_client.publish_page_reel(
        PublishPageReelRequest(video_url=VIDEO)
    )
    assert (result.id, result.status) == ("777", "processing")


@pytest.mark.asyncio
async def test_unreachable_video_publishes_nothing(reel_client):
    reel_client.client.head.return_value = MagicMock(
        status_code=200, headers={"content-type": "text/html"}
    )
    for name in ("publish_facebook_reel", "cross_post"):
        arguments = {"video_url": VIDEO, "caption": "Hi", "confirm": True}
        result = await _call(reel_client, name, arguments)
        assert "video file directly" in result["error"]
    reel_client.client.post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["publish_facebook_reel", "cross_post"])
async def test_video_tools_only_preview_without_confirm(reel_client, name):
    result = await _call(reel_client, name, {"video_url": VIDEO, "caption": "Hi"})
    assert result["data"]["status"] == "preview_not_published"
    reel_client.client.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_cross_post_video_uses_reels_on_both(reel_client):
    reel_client.publish_reel = AsyncMock(
        return_value=PublishMediaResponse(id="m1", status="published")
    )
    result = await reel_client.cross_post(
        CrossPostRequest(video_url=VIDEO, caption="Hi", facebook_message="Hello")
    )

    assert reel_client.publish_reel.await_args.args[0].caption == "Hi"
    finish = reel_client.client.post.call_args.kwargs["json"]
    assert finish["description"] == "Hello"
    assert (result["instagram"]["id"], result["facebook"]["id"]) == ("m1", "777")


@pytest.mark.asyncio
async def test_delete_reel_only_from_own_page(reel_client):
    reel_client.client.get.side_effect = None
    reel_client.client.get.return_value = _response({"data": [{"id": "777"}]})
    reel_client.client.delete = AsyncMock(return_value=_response({"success": True}))

    with pytest.raises(InstagramAPIError, match="No such post"):
        await reel_client.delete_page_post("778")
    reel_client.client.delete.assert_not_awaited()

    assert await reel_client.delete_page_post("777") == {"id": "777"}
    assert reel_client.client.delete.call_args.args[0].endswith("/v27.0/777")


@pytest.fixture
def media_client(client):
    """Client whose configured account is @shop."""
    client.get_profile_info = AsyncMock(return_value=MagicMock(username="shop"))
    client.client.get.return_value = _response({"id": "55", "username": "shop"})
    client.client.delete = AsyncMock(return_value=_response({"success": True}))
    return client


@pytest.mark.asyncio
async def test_delete_instagram_media_previews_then_deletes(media_client):
    media_client._cache["old"] = {"data": {}}

    result = await _call(media_client, "delete_instagram_media", {"media_id": "55"})
    assert result["data"]["status"] == "preview_not_deleted"
    media_client.client.delete.assert_not_awaited()

    result = await _call(
        media_client, "delete_instagram_media", {"media_id": "55", "confirm": True}
    )
    assert result["data"]["status"] == "deleted"
    call = media_client.client.delete.call_args
    assert call.args[0] == "https://graph.facebook.com/v27.0/55"
    assert call.kwargs["params"] == {"access_token": "system-token"}
    assert not media_client._cache


@pytest.mark.asyncio
@pytest.mark.parametrize("media", [{"id": "55", "username": "other"}, {"id": "55"}])
async def test_delete_instagram_media_only_from_own_account(media_client, media):
    media_client.client.get.return_value = _response(media)
    with pytest.raises(InstagramAPIError, match="does not belong"):
        await media_client.delete_media("55")
    media_client.client.delete.assert_not_awaited()
