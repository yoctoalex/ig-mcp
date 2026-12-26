"""Small image host for social media posts.

Two listeners share one directory:
- PUBLIC_PORT serves images read-only and is safe to expose to the internet.
- UPLOAD_PORT accepts uploads with a bearer token; keep it on the local network.
"""

import asyncio
import io
import os
import re
import secrets
import sys
import time
from pathlib import Path

import uvicorn
from PIL import Image, ImageOps
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

PUBLIC_PORT = 8080
UPLOAD_PORT = 8081
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_PIXELS = 50_000_000
# Instagram scales anything wider down to 1440 px and rejects files over 8 MB.
MAX_WIDTH = 1440
MAX_HEIGHT = 2560
FORMATS = ("JPEG", "PNG", "WEBP")
NAME_RE = re.compile(r"[A-Za-z0-9_-]{22}\.jpg")


class BadImage(ValueError):
    """The upload is not an image this service accepts."""


def to_jpeg(data: bytes) -> tuple[bytes, int, int]:
    """Re-encode as an sRGB-style JPEG, dropping EXIF such as GPS location."""
    try:
        with Image.open(io.BytesIO(data), formats=FORMATS) as source:
            if source.width * source.height > MAX_PIXELS:
                raise BadImage("Image has too many pixels")
            icc_profile = source.info.get("icc_profile")
            if source.mode not in ("RGB", "RGBA", "P", "PA", "L", "LA"):
                icc_profile = None
            image = ImageOps.exif_transpose(source).convert("RGBA")
    except BadImage:
        raise
    except Exception as exc:
        raise BadImage("Send a valid JPEG, PNG or WebP image") from exc

    image.thumbnail((MAX_WIDTH, MAX_HEIGHT), Image.Resampling.LANCZOS)
    flat = Image.new("RGB", image.size, "white")
    flat.paste(image, mask=image.getchannel("A"))
    output = io.BytesIO()
    options = {"icc_profile": icc_profile} if icc_profile else {}
    flat.save(output, "JPEG", quality=92, subsampling=0, optimize=True, **options)
    return output.getvalue(), flat.width, flat.height


def delete_expired(directory: Path, ttl_days: int) -> None:
    """Delete images older than ttl_days; 0 keeps them forever."""
    if ttl_days <= 0:
        return
    cutoff = time.time() - ttl_days * 86400
    for path in directory.glob("*.jpg"):
        if path.stat().st_mtime < cutoff:
            path.unlink(missing_ok=True)


def create_public_app(directory: Path) -> Starlette:
    """Read-only app: one image by its unguessable name, no listing."""

    async def image(request: Request) -> Response:
        name = request.path_params["name"]
        path = directory / name
        if not NAME_RE.fullmatch(name) or not path.is_file():
            return PlainTextResponse("Not found", status_code=404)
        return FileResponse(
            path,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "public, max-age=86400",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def health(_request: Request) -> Response:
        return PlainTextResponse("ok")

    return Starlette(routes=[Route("/healthz", health), Route("/{name}", image)])


def create_upload_app(
    directory: Path, token: str, public_base_url: str, ttl_days: int
) -> Starlette:
    """Authenticated app that stores and deletes images."""
    expected = f"Bearer {token}".encode()

    def unauthorized(request: Request) -> Response | None:
        provided = request.headers.get("authorization", "").encode()
        if secrets.compare_digest(provided, expected):
            return None
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    async def upload(request: Request) -> Response:
        if denied := unauthorized(request):
            return denied
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_UPLOAD_BYTES:
                return JSONResponse({"error": "Image is over 20 MB"}, status_code=413)
        try:
            jpeg, width, height = await run_in_threadpool(to_jpeg, bytes(body))
        except BadImage as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        delete_expired(directory, ttl_days)
        name = f"{secrets.token_urlsafe(16)}.jpg"
        partial = directory / f"{name}.part"
        partial.write_bytes(jpeg)
        partial.replace(directory / name)
        return JSONResponse(
            {
                "url": f"{public_base_url}/{name}",
                "name": name,
                "width": width,
                "height": height,
                "bytes": len(jpeg),
            },
            status_code=201,
        )

    async def delete(request: Request) -> Response:
        if denied := unauthorized(request):
            return denied
        name = request.path_params["name"]
        path = directory / name
        if not NAME_RE.fullmatch(name) or not path.is_file():
            return JSONResponse({"error": "not found"}, status_code=404)
        path.unlink()
        return JSONResponse({"deleted": name})

    return Starlette(
        routes=[
            Route("/upload", upload, methods=["POST"]),
            Route("/{name}", delete, methods=["DELETE"]),
        ]
    )


async def main() -> None:
    """Run both listeners until one of them stops."""
    token = os.environ.get("MEDIA_UPLOAD_TOKEN", "").strip()
    base_url = os.environ.get("MEDIA_PUBLIC_BASE_URL", "").strip().rstrip("/")
    ttl_days = int(os.environ.get("MEDIA_TTL_DAYS") or 30)
    directory = Path(os.environ.get("MEDIA_DIR", "/data"))
    if len(token) < 32:
        sys.exit("MEDIA_UPLOAD_TOKEN must be set to at least 32 characters")
    if not base_url.startswith("https://"):
        sys.exit("MEDIA_PUBLIC_BASE_URL must be set to an https:// URL")

    def server(app: Starlette, port: int) -> uvicorn.Server:
        return uvicorn.Server(
            uvicorn.Config(
                app,
                host="0.0.0.0",
                port=port,
                log_level="warning",
                server_header=False,
                limit_concurrency=50,
            )
        )

    servers = [
        server(create_public_app(directory), PUBLIC_PORT),
        server(
            create_upload_app(directory, token, base_url, ttl_days),
            UPLOAD_PORT,
        ),
    ]
    tasks = [asyncio.create_task(s.serve()) for s in servers]
    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for s in servers:
        s.should_exit = True
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
