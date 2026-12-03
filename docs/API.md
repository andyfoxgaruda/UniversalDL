# UniversalDL API

Script clients send `Authorization: Bearer <UDL_API_TOKEN>`. For browser sessions, `POST /api/login` accepts `{"password":"…"}` and the `X-UDL-Client: web` header, returning a session cookie and CSRF value. The browser includes `X-CSRF-Token` on state-changing requests. The signed session expires after 12 hours.

| Method and route | Purpose |
| --- | --- |
| `GET /health` | Basic anonymous health check |
| `POST /api/jobs` | Submit up to 30 URLs |
| `POST /api/analyze` | Analyze one URL without downloading |
| `POST /api/webhook` | Submit one URL using a Bearer token |
| `GET /api/jobs` | List jobs with `page`, `state`, `q` and `sort` |
| `GET /api/history` | List completed, failed, cancelled and analyzed jobs |
| `GET /api/jobs/{id}` | Job state, original URL and file metadata |
| `GET /api/jobs/{id}/candidates` | Normalized discovery results |
| `GET /api/jobs/{id}/events` | Sanitized stage outcomes |
| `POST /api/jobs/{id}/action` | Select a candidate or change a job |
| `POST /api/bulk` | Apply an action to up to 100 job IDs |
| `GET /api/jobs/{id}/file` | Stream the saved file, with Range support. Use `?download=true` for attachment |
| `GET /api/jobs/{id}/thumbnail` | Read the optional JPEG |
| `GET /api/storage` | Volume availability, space and available subfolders |
| `GET /api/settings`, `PUT /api/settings` | Read or replace application settings |
| `GET /api/engines`, `GET /api/diagnostics` | Engine versions, integrity check, heartbeat and errors |
| `GET /api/stream` | Server-Sent Events. A `change` event tells clients to refresh relevant resources |
| `GET /api/openapi.json` | Authenticated OpenAPI schema |

## Submit jobs

```sh
curl -fsS https://downloads.example.net/api/jobs \
  -H "Authorization: Bearer $UDL_API_TOKEN" \
  -H 'Content-Type: application/json' \
  --data '{"urls":["https://example.org/video"],"quality":720,"container":"mkv","deep":true}'
```

Success returns HTTP 202 with `{"jobs":[{"id":"…","duplicate":false}]}`. Use `mode: "auto"` to download, `"manual"` to select a result, or `"analyze"` for analysis. Optional fields include `folder` (relative to the media bind mount), `filename` (extension is added), `engine`, and `live_seconds`. A quality of 0 means best available. Saved names include a short job ID to avoid filename collisions.

Use `POST /api/jobs/{id}/action` with one of:

- `{"action":"select","candidate":"<candidate id>"}` to download a validated source.
- `{"action":"pause"}`, `{"action":"resume"}`, `{"action":"cancel"}`, or `{"action":"retry"}`.
- `{"action":"priority","priority":25}` to change the claim order. Higher numbers run sooner within the waiting queue.
- `{"action":"delete"}` to remove a terminal queue entry. The media file stays on disk.
- `{"action":"delete_file","confirm":true}` to delete that job's saved media and thumbnail.

List results use a zero-based page number and return at most 100 records, with `more` indicating another page. Sort choices are `newest`, `oldest`, `size`, and `title`. Common errors include 401 for authentication, 403 for CSRF or a session using the webhook, 409 for an action unavailable in the current state, 422 for invalid input, and 429 for rate limits.

## Shortcuts and webhooks

Use HTTP POST to `/api/webhook`, set `Content-Type: application/json` and the Bearer header, and send `{"url":"<shared URL>"}`. In Android HTTP Shortcuts or iOS Shortcuts, map the incoming share URL to the JSON `url` field. In n8n use an HTTP Request node and store the token as a credential. A Telegram bot that submits URLs can make the same request from a service running on your network.
