# Image host

Instagram only accepts images from a public HTTPS URL. This service stores an
image and returns such a URL. `docker compose up -d --build` runs it next to the
MCP server.

| Port | Purpose | Exposure |
| ---- | ------- | -------- |
| 8002 | `GET /<name>.jpg`, `GET /healthz` | Point the public HTTPS domain here |
| 8003 | `POST /upload`, `DELETE /<name>.jpg`, bearer token required | Local network only |

Set `MEDIA_PUBLIC_BASE_URL` and `MEDIA_UPLOAD_TOKEN` in `.env`.

```bash
curl --data-binary @post.png -H "Authorization: Bearer $MEDIA_UPLOAD_TOKEN" \
  http://192.168.1.40:8003/upload
```

- Accepts JPEG, PNG and WebP up to 20 MB and always stores a JPEG, at most
  1440 px wide, without EXIF metadata. Transparency becomes white.
- Names are random and there is no listing, but anyone with a URL can open it.
- Images older than `MEDIA_TTL_DAYS` (30) are deleted on the next upload.
  Instagram and Facebook keep their own copies of published images.
