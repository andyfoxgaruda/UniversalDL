# Verification

## Automated tests

On December 4, 2026, the Windows workspace passed **32 tests**. The run used Python 3.14, Playwright 1.65.3 with its installed Chromium headless shell, FFmpeg and FFprobe 8.0.1, and N_m3u8DL-RE 0.6.0. All media originated in controlled local fixtures.

| Check | Result |
| --- | --- |
| Progressive MP4, static HTML5 extraction and ad ranking | Passed |
| Delayed JavaScript, nested iframes, JSON discovery, extensionless media and authorized request context | Passed with Chromium |
| HLS TS, fragmented MP4, alternate audio, DASH audio/video and split progressive tracks | Passed with real media tools |
| Forced primary adaptive route failure and N_m3u8DL-RE fallback | Passed with the real upstream executable |
| Encrypted HLS and DASH protection detection | Passed |
| Range resume, verified output, SQLite recovery and deduplication | Passed |
| Missing or incorrect HDD marker, path confinement, private-address rejection and mixed DNS rejection | Passed |
| Login, session, CSRF, webhook, job controls and API contract | Passed |
| Mobile Chromium smoke test for sign-in, submission, queue navigation and job details | Passed |
| Locked dependency consistency, Python compilation, frontend JavaScript syntax | Passed |
| Production and fixture Compose configuration parsing | Passed |
| Linux Docker build, container startup, Chromium sandbox, Docker restart and Btrfs write | **Blocked by the unavailable Docker daemon in this workspace** |

The suite emitted one deprecation warning from Starlette's TestClient HTTP client dependency. No tests were skipped in the recorded run.

## Run the fixture suite

```sh
uv sync --locked
uv run playwright install chromium --only-shell
uv run pytest -q
```

Put FFmpeg, FFprobe, and N_m3u8DL-RE on PATH to exercise all download routes. On Windows, set `PLAYWRIGHT_BROWSERS_PATH` to the directory used to install Playwright's browser. The local Chromium test uses a fixture-only proxy mapping. Production egress has no fixture bypass.

For the Gluetun DNS test, install the egress wheel with `python -m pip install --require-hashes -r deploy/egress-requirements.lock` in the test environment. The Gluetun follow-up run passed 39 tests and validated both the Compose override and the merged Dockhand configuration. The actual VPN route still needs a check on the Docker host using the README command.

## Verify the Docker deployment

```sh
sh tests/docker-smoke.sh
```

This builds and starts the stack, waits for service health checks, submits a browser-only job through the API, and checks that a verified video reaches the bind mount. It restarts the web and worker, queries history again, then removes the test storage marker and checks that another job waits for storage. It uses a separate Compose project and test directory and cleans up its own containers and database volume. Test media remain in the temporary directory printed on exit.

When running on the real NAS, also run the host mount check in the README. The smoke uses a temporary Linux bind mount so its storage test does not require temporarily unplugging an actual HDD.
