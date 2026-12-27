"""One-time upload keys for the companion media host (see media_server)."""

import hashlib
import hmac
import secrets
import time
from typing import Any, Dict

from .config import InstagramMCPSettings

UPLOAD_KEY_TTL_SECONDS = 15 * 60


def create_upload_key(token: str, ttl_seconds: int = UPLOAD_KEY_TTL_SECONDS) -> str:
    """Sign a key that media_server accepts for one successful upload."""
    payload = f"once.{int(time.time()) + ttl_seconds}.{secrets.token_urlsafe(16)}"
    signature = hmac.new(token.encode(), payload.encode(), hashlib.sha256)
    return f"{payload}.{signature.hexdigest()}"


def prepare_upload(settings: InstagramMCPSettings) -> Dict[str, Any]:
    """Return everything a client needs to upload files itself."""
    token = (settings.media_upload_token or "").strip()
    base_url = (settings.media_upload_url or "").strip().rstrip("/")
    if not token or not base_url:
        raise ValueError(
            "File uploads need MEDIA_UPLOAD_TOKEN and MEDIA_UPLOAD_URL; "
            "see media_server/README.md"
        )
    url = f"{base_url}/upload"
    key = create_upload_key(token)
    return {
        "status": "ready_for_upload",
        "upload_url": url,
        "upload_key": key,
        "expires_in_seconds": UPLOAD_KEY_TTL_SECONDS,
        "command": (
            f'curl.exe -sS -H "Authorization: Bearer {key}" '
            f'-F "files=@FIRST_FILE" -F "files=@SECOND_FILE" {url}'
        ),
        "next_step": (
            "Run the command with the real file paths, in the order they should "
            "appear. Outside Windows use curl instead of curl.exe. The JSON "
            "response lists a public url for each file."
        ),
    }
