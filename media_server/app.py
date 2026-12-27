"""Small image and video host for social media posts.

Two listeners share one directory:
- PUBLIC_PORT serves files read-only and is safe to expose to the internet.
- UPLOAD_PORT accepts uploads with a bearer token; keep it on the local network.
"""

import asyncio
import io
import json
import os
import re
import secrets
import subprocess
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
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_VIDEO_BYTES = 500 * 1024 * 1024
MAX_PIXELS = 50_000_000
# Instagram scales anything wider down to 1440 px and rejects files over 8 MB.
MAX_WIDTH = 1440
MAX_HEIGHT = 2560
FORMATS = ("JPEG", "PNG", "WEBP")
NAME_RE = re.compile(r"[A-Za-z0-9_-]{22}\.(?:jpg|mp4)")
MEDIA_TYPES = {".jpg": "image/jpeg", ".mp4": "video/mp4"}

FFMPEG_TIMEOUT_SECONDS = 900
# Caps the short side at 1080 px and keeps both sides even, as H.264 requires.
SCALE = (
    "scale="
    "w='if(gt(iw,ih),-2,trunc(min(1080,iw)/2)*2)':"
    "h='if(gt(iw,ih),trunc(min(1080,ih)/2)*2,-2)'"
)
# Limits both Instagram and Facebook Reels accept.
REEL_SECONDS = (3, 90)
REEL_MIN_SIZE = (540, 960)


class BadMedia(ValueError):
    """The upload is not a file this service accepts."""


def to_jpeg(data: bytes) -> tuple[bytes, int, int]:
    """Re-encode as an sRGB-style JPEG, dropping EXIF such as GPS location."""
    try:
        with Image.open(io.BytesIO(data), formats=FORMATS) as source:
            if source.width * source.height > MAX_PIXELS:
                raise BadMedia("Image has too many pixels")
            icc_profile = source.info.get("icc_profile")
            if source.mode not in ("RGB", "RGBA", "P", "PA", "L", "LA"):
                icc_profile = None
            image = ImageOps.exif_transpose(source).convert("RGBA")
    except BadMedia:
        raise
    except Exception as exc:
        raise BadMedia(
            "Send a JPEG, PNG or WebP image, or an MP4 or MOV video"
        ) from exc

    image.thumbnail((MAX_WIDTH, MAX_HEIGHT), Image.Resampling.LANCZOS)
    flat = Image.new("RGB", image.size, "white")
    flat.paste(image, mask=image.getchannel("A"))
    output = io.BytesIO()
    options = {"icc_profile": icc_profile} if icc_profile else {}
    flat.save(output, "JPEG", quality=92, subsampling=0, optimize=True, **options)
    return output.getvalue(), flat.width, flat.height


def convert_video(source: Path, target: Path) -> None:
    """Re-encode to what both networks accept, dropping metadata.

    H.264 and AAC in MP4 at a constant 30 fps, closed 2-second GOPs, index at
    the front and no edit lists.
    """
    command = [
        *("ffmpeg", "-nostdin", "-v", "error", "-y"),
        # Only ever read this one file, and only as MP4/MOV.
        *("-protocol_whitelist", "file", "-f", "mov", "-i", str(source)),
        *("-map", "0:v:0", "-map", "0:a:0?", "-map_metadata", "-1"),
        *("-map_chapters", "-1", "-vf", f"{SCALE},setsar=1,fps=30,format=yuv420p"),
        *("-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-threads", "2"),
        *("-maxrate", "20M", "-bufsize", "40M"),
        *("-g", "60", "-bf", "0", "-flags", "+cgop"),
        *("-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"),
        *("-movflags", "+faststart", "-use_editlist", "0", "-f", "mp4", str(target)),
    ]
    try:
        subprocess.run(
            command, check=True, capture_output=True, timeout=FFMPEG_TIMEOUT_SECONDS
        )
    except subprocess.TimeoutExpired as exc:
        raise BadMedia("Video took too long to convert") from exc
    except subprocess.CalledProcessError as exc:
        print(exc.stderr.decode(errors="replace")[-500:], file=sys.stderr)
        raise BadMedia("Could not read the video; send an MP4 or MOV file") from exc


def probe_video(path: Path) -> tuple[int, int, float]:
    """Return width, height and duration in seconds."""
    result = subprocess.run(
        [
            *("ffprobe", "-v", "error", "-select_streams", "v:0"),
            *("-show_entries", "stream=width,height:format=duration"),
            *("-of", "json", str(path)),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    info = json.loads(result.stdout)
    stream = info["streams"][0]
    return stream["width"], stream["height"], float(info["format"]["duration"])


def reel_problems(width: int, height: int, seconds: float) -> list[str]:
    """Explain why a video would not work as a Reel on both networks."""
    problems = []
    if abs(width / height - 9 / 16) > 0.01:
        problems.append("Facebook Reels need a 9:16 aspect ratio")
    if width < REEL_MIN_SIZE[0] or height < REEL_MIN_SIZE[1]:
        problems.append("Facebook Reels need at least 540x960 pixels")
    if not REEL_SECONDS[0] <= seconds <= REEL_SECONDS[1]:
        problems.append(
            "Reels must be 3 to 90 seconds on Facebook, "
            "3 seconds to 15 minutes on Instagram"
        )
    return problems


def delete_expired(directory: Path, ttl_days: int) -> None:
    """Delete files older than ttl_days; 0 keeps them forever."""
    if ttl_days <= 0:
        return
    cutoff = time.time() - ttl_days * 86400
    for path in directory.iterdir():
        if path.suffix in MEDIA_TYPES and path.stat().st_mtime < cutoff:
            path.unlink(missing_ok=True)


def create_public_app(directory: Path) -> Starlette:
    """Read-only app: one file by its unguessable name, no listing."""

    async def media(request: Request) -> Response:
        name = request.path_params["name"]
        path = directory / name
        if not NAME_RE.fullmatch(name) or not path.is_file():
            return PlainTextResponse("Not found", status_code=404)
        return FileResponse(
            path,
            media_type=MEDIA_TYPES[path.suffix],
            headers={
                "Cache-Control": "public, max-age=86400",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def health(_request: Request) -> Response:
        return PlainTextResponse("ok")

    return Starlette(routes=[Route("/healthz", health), Route("/{name}", media)])


def create_upload_app(
    directory: Path, token: str, public_base_url: str, ttl_days: int
) -> Starlette:
    """Authenticated app that stores and deletes files."""
    expected = f"Bearer {token}".encode()
    # One conversion at a time keeps memory use bounded.
    video_slot = asyncio.Semaphore(1)

    def unauthorized(request: Request) -> Response | None:
        provided = request.headers.get("authorization", "").encode()
        if secrets.compare_digest(provided, expected):
            return None
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    async def store_image(source: Path, partial: Path) -> dict:
        data = await run_in_threadpool(source.read_bytes)
        jpeg, width, height = await run_in_threadpool(to_jpeg, data)
        await run_in_threadpool(partial.write_bytes, jpeg)
        return {"type": "image", "width": width, "height": height}

    async def store_video(source: Path, partial: Path) -> dict:
        async with video_slot:
            await run_in_threadpool(convert_video, source, partial)
        width, height, seconds = await run_in_threadpool(probe_video, partial)
        return {
            "type": "video",
            "width": width,
            "height": height,
            "seconds": round(seconds, 1),
            "reel_problems": reel_problems(width, height, seconds),
        }

    async def upload(request: Request) -> Response:
        if denied := unauthorized(request):
            return denied
        stem = secrets.token_urlsafe(16)
        source = directory / f"{stem}.upload.part"
        partial = directory / f"{stem}.part"
        try:
            size = 0
            head = b""
            with source.open("wb") as file:
                async for chunk in request.stream():
                    size += len(chunk)
                    head = (head + chunk[:12])[:12] if len(head) < 12 else head
                    is_video = head[4:8] == b"ftyp"
                    limit = MAX_VIDEO_BYTES if is_video else MAX_IMAGE_BYTES
                    if size > limit:
                        return JSONResponse(
                            {"error": "Over 20 MB for images or 500 MB for videos"},
                            status_code=413,
                        )
                    file.write(chunk)

            # MP4 and MOV files start with an "ftyp" box.
            is_video = head[4:8] == b"ftyp"
            store = store_video if is_video else store_image
            try:
                details = await store(source, partial)
            except BadMedia as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)

            delete_expired(directory, ttl_days)
            name = stem + (".mp4" if is_video else ".jpg")
            partial.replace(directory / name)
            return JSONResponse(
                {
                    "url": f"{public_base_url}/{name}",
                    "name": name,
                    "bytes": (directory / name).stat().st_size,
                    **details,
                },
                status_code=201,
            )
        finally:
            source.unlink(missing_ok=True)
            partial.unlink(missing_ok=True)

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

    # Left behind if the container was stopped mid-upload.
    for leftover in directory.glob("*.part"):
        leftover.unlink(missing_ok=True)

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
