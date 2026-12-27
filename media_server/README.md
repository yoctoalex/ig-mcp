# Media host

Instagram only accepts images and videos from a public HTTPS URL. This service
stores a file and returns such a URL. `docker compose up -d --build` runs it next
to the MCP server.

| Port | Purpose | Exposure |
| ---- | ------- | -------- |
| 8002 | `GET /<name>`, `GET /healthz` | Point the public HTTPS domain here |
| 8003 | `POST /upload`, `DELETE /<name>`, bearer token or one-time key required | Local network only |

Set `MEDIA_PUBLIC_BASE_URL` and `MEDIA_UPLOAD_TOKEN` in `.env`.

```bash
curl -T post.png -X POST -H "Authorization: Bearer $MEDIA_UPLOAD_TOKEN" \
  http://192.168.1.40:8003/upload
```

Send up to 10 files at once, for example for a carousel, as a multipart form of at
most 500 MB in total:

```bash
curl -F "files=@1.png" -F "files=@2.png" -F "files=@3.png" \
  -H "Authorization: Bearer $MEDIA_UPLOAD_TOKEN" http://192.168.1.40:8003/upload
```

The response lists the results in the same order under `files`. If any file is
rejected, none is saved.

MCP clients do not need the token. The `upload_media` tool gives them a key for
this endpoint that works for one successful upload within 15 minutes and cannot
delete files. The client sends the files itself, so it needs a shell and access to
port 8003.

- **Images:** JPEG, PNG or WebP up to 20 MB. Stored as JPEG, at most 1440 px
  wide. Transparency becomes white.
- **Videos:** MP4 or MOV up to 500 MB. Converted to H.264/AAC at 30 fps with a
  short side of at most 1080 px, so the request can take a few minutes. HDR is
  not tone-mapped. The aspect ratio is kept; `reel_problems` in the response lists
  what would stop the video from working as a Reel on both networks.
- Metadata such as GPS location is removed from both.
- Names are random and there is no listing, but anyone with a URL can open it.
- Files older than `MEDIA_TTL_DAYS` (30) are deleted on the next upload.
  Instagram and Facebook keep their own copies of published media.
