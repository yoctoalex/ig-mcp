"""Tests for the Streamable HTTP transport."""

import os
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

from src.config import reload_settings
from src.instagram_mcp_server import InstagramMCPServer

ENV = {
    "INSTAGRAM_AUTH_MODE": "facebook_login",
    "INSTAGRAM_ACCESS_TOKEN": "test-token",
    "FACEBOOK_APP_ID": "1",
    "FACEBOOK_APP_SECRET": "test-secret",
}
HEADERS = {"Accept": "application/json, text/event-stream"}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}


@pytest.fixture
def server():
    with patch.dict(os.environ, ENV):
        reload_settings()
        yield InstagramMCPServer()


def _initialize(server, bind_host, base_url):
    app = server._build_streamable_http_app(path="/mcp", host=bind_host)
    with TestClient(app, base_url=base_url) as client:
        return client.post("/mcp", json=INITIALIZE, headers=HEADERS)


def test_initialize_on_loopback(server):
    response = _initialize(server, "127.0.0.1", "http://127.0.0.1:8000")
    assert response.status_code == 200
    assert "instagram-mcp-server" in response.text


def test_loopback_rejects_foreign_host_header(server):
    response = _initialize(server, "127.0.0.1", "http://evil.example")
    assert response.status_code == 421


def test_remote_bind_accepts_proxy_host_header(server):
    response = _initialize(server, "0.0.0.0", "http://mcp.example.com")
    assert response.status_code == 200
