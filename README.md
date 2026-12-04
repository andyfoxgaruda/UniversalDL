# UniversalDL

UniversalDL discovers authorized videos from webpages and saves them to your own storage. Submit a URL for automatic downloading, or analyze it first to inspect source candidates and the discovery log. The web interface includes a persistent queue, history, configuration, and diagnostics.

Normal browser scans finish once playable media has been observed and the candidate set has settled. Deep discovery keeps the longer inspection window for slow or complex pages.

## Deploy on Debian with Dockhand

### Single-container quick start

Use [compose.simple.yml](compose.simple.yml) for one Linux amd64 container. Save the [Chromium sandbox profile](deploy/chromium-seccomp.json) as `chromium-seccomp.json` beside it. Mount the HDD, create its downloads directory, and place an empty `.universaldl-storage` marker there while the HDD is mounted. The directory must be writable by UID/GID 1000. Run `docker compose -f compose.simple.yml up -d` and open `http://<server-LAN-IP>:8787` directly to choose a password and review storage. The wizard runs once. Keep the port on your trusted LAN and complete setup before exposing the dashboard through a reverse proxy.

To provision a fresh install without the wizard, set `UDL_ADMIN_PASSWORD` in Dockhand's stack environment. For an existing install, sign in with your current password and use **Settings → Change password**. Passwords chosen in the UI must be at least six characters. Changing the password signs out other dashboard sessions. The HDD marker and sandbox profile are one-time host setup. The marker prevents a missing disk from redirecting downloads to the system drive.

On the Debian server, create the marker only after confirming the disk is mounted. Change `/mnt/media/downloads` if you mapped another folder.

```sh
mountpoint -q /mnt/media && sudo touch /mnt/media/downloads/.universaldl-storage
```

In Dockhand, place the profile beside the Compose file **from Dockhand's point of view**. If it reports a missing file, its error gives the exact destination. For a container named `dockhand`, copy it into that directory with `docker cp chromium-seccomp.json dockhand:/path/from/the/error/chromium-seccomp.json`. Then redeploy.

The single image runs Chromium with its sandbox enabled. Use the multi-service setup below if you also want a container boundary between the browser and the worker or the separate Gluetun bridge.

For a **Linux amd64** server, you can deploy prebuilt images without a source checkout. Put [compose.prebuilt.yml](compose.prebuilt.yml), [the Chromium seccomp profile](deploy/chromium-seccomp.json) saved as `chromium-seccomp.json`, and [.env.example](.env.example) copied to `.env` in the same directory. Follow the HDD and environment setup below, then run:

```sh
docker compose -f compose.prebuilt.yml up -d --pull always --wait
```

For Gluetun, also download [compose.prebuilt.gluetun.yml](compose.prebuilt.gluetun.yml) and add `-f compose.prebuilt.gluetun.yml` before `up`. Use the same project name if migrating an existing stack so it retains the data volume. In Dockhand, select the prebuilt Compose file. For a single-file Gluetun stack, merge the two prebuilt files with the same `config` command shown below for the source build.

GitHub Actions publishes `latest` and commit-specific `sha-<12 characters>` tags after the Docker smoke test passes. Set `UDL_IMAGE_TAG` to pin all three images to one revision. Use the source-build instructions for ARM64 or custom UID/GID builds. Prebuilt images run with UID/GID 1000.

### Source build and storage setup

Use Docker Compose v2 on an amd64 or arm64 host. Keep the project and Docker's data root on your SSD.

1. Mount the USB HDD at `/mnt/media` using its Btrfs filesystem UUID. Make sure the mount is present before creating its downloads directory.

   ```sh
   findmnt --mountpoint /mnt/media -o TARGET,SOURCE,FSTYPE
   mountpoint -q /mnt/media && sudo install -d -o 1000 -g 1000 -m 0750 /mnt/media/downloads
   ```

2. Generate three independent random values. Use them for the HDD marker, the administrator password, and the session secret. Generate a fourth for the optional API token.

   ```sh
   openssl rand -hex 32
   ```

   Write the chosen marker value to the mounted disk. Use the same value for `UDL_STORAGE_ID` in Dockhand.

   ```sh
   mountpoint -q /mnt/media && sudo -u '#1000' tee /mnt/media/downloads/.universaldl-storage
   ```

   Paste the marker value, press Enter, then Ctrl+D. Set `UDL_UID` and `UDL_GID` to the owner of the download directory if you use different IDs.

3. Point a Dockhand Compose stack at the full project directory on the Debian server, or have Dockhand check out a repository containing this directory. The build context needs the source, `Dockerfile`, lockfile, and `deploy/chromium-seccomp.json` alongside `docker-compose.yml`. Enter the values from [.env.example](.env.example) as stack variables. In a shell deployment, copy the example to `.env`, restrict its permissions, then run:

   ```sh
   docker compose config --quiet
   docker compose up -d --build --wait
   ```

4. Open `http://<server-address>:8787` and sign in. Set port and bind address with `UDL_PORT` and `UDL_BIND`. For an HTTPS reverse proxy, set `UDL_SECURE_COOKIE=1` and `UDL_ALLOWED_HOSTS` to your application hostname(s). Set the reverse proxy to preserve the host header, allow streaming responses, and disable buffering for `/api/stream`. Limit the plain HTTP port to your trusted LAN or bind it to loopback behind the reverse proxy. The web password authenticates the single administrator account. Anyone with the API token has administrator access.

### Use an existing Gluetun container

Start Gluetun on the same Docker host with its firewall, local DNS, and health server enabled. Set `UDL_GLUETUN_CONTAINER` in UniversalDL's environment to the running container's name if it differs from `gluetun`. Set `UDL_GLUETUN_HEALTH_PORT` only if you changed Gluetun's local health port from `9999`. Configure the VPN provider and country in Gluetun. [Gluetun container attachment](https://github.com/qdm12/gluetun-wiki/blob/main/setup/connect-a-container-to-gluetun.md)

From the UniversalDL project directory, start the stack with the override:

```sh
docker compose -f docker-compose.yml -f docker-compose.gluetun.yml up -d --build --wait
```

For a single-file Dockhand stack, generate the merged file in the project root. This retains environment placeholders and project-relative paths.

```sh
docker compose -f docker-compose.yml -f docker-compose.gluetun.yml \
  config --no-interpolate --no-path-resolution --no-env-resolution > compose.dockhand.yml
```

Set the existing stack's Compose path to `compose.dockhand.yml` and redeploy with the same stack name to retain its data volume. Keep the merged file alongside the `Dockerfile`, `deploy/`, and application source. The dashboard stays on the usual LAN port. Download and extraction traffic uses Gluetun, and a missing or unhealthy tunnel stops new outbound proxy requests. Gluetun's firewall controls existing connections if the tunnel drops. The optional Telegram integration still runs on the web service's regular network. [Gluetun firewall](https://github.com/qdm12/gluetun-wiki/blob/main/faq/firewall.md)

To verify the route from the running worker, compare its public IP with the VPN exit IP reported by Gluetun:

```sh
docker compose -f docker-compose.yml -f docker-compose.gluetun.yml exec worker \
  python -c 'import httpx; from unidl.config import PROXY; r=httpx.get("https://api.ipify.org", proxy=PROXY, trust_env=False, timeout=10); r.raise_for_status(); print(r.text)'
```

If the Gluetun container is recreated, recreate UniversalDL's `egress` service so it joins the new network namespace.

### Storage changes and recovery

Before starting or redeploying, use `deploy/check-mount.sh` to verify that the expected HDD is actually mounted and owns the downloads directory:

```sh
export UDL_STORAGE_ID='<value on your disk>'
sh deploy/check-mount.sh
```

You can use the same script as an `ExecStartPre` check if systemd starts this stack. Add `RequiresMountsFor=/mnt/media` to that service, and use the UUID-based host mount. Compose uses `create_host_path: false` and the application verifies the marker before writing. An absent drive or a low-space threshold puts downloads in **Waiting storage**. Analyze-only jobs can still run. If Docker started while the disk was unmounted, verify the mount and recreate the web and worker containers so Docker establishes the correct bind mount again.

To relocate the bind mount, create the directory and its marker on the intended volume, update `UDL_DOWNLOAD_PATH`, and recreate the stack. UI download locations are relative to the mounted directory. Back up both the media directory and the `data` Docker volume. Use SQLite's backup command or stop the app and worker before copying the live database and its WAL files. `docker compose down` retains history. Removing the `data` volume deletes history and configuration.

### Authorized sessions and notifications

Use Settings to choose enabled engines, their order, worker limits, timeouts, and storage thresholds. For authorized browser sessions, place a Netscape-format cookie file at `/data/cookies.txt` in the stack's SSD-backed volume, readable by the application UID. The browser gets cookies scoped to their domain for each isolated scan. Restrict access to this volume, which also holds candidate URLs and request context for manually selected and retried downloads.

To send Telegram notifications, configure `UDL_TELEGRAM_TOKEN` and `UDL_TELEGRAM_CHAT` in the web service and enable notifications in Settings. The web service talks to Telegram only when configured. Notification delivery is retried within the same day; duplicate delivery can occur during a restart.

## API and mobile

The [browser extension and Nginx Proxy Manager guide](docs/EXTENSION.md) covers manual installation, scoped API tokens, and HTTPS setup. The extension sends webpage and link URLs to the server and shows the active queue.

The [API reference](docs/API.md) includes curl and shortcut examples. After logging in, `/api/openapi.json` exposes the current schema. Use a Bearer token for scripts, HTTP Shortcuts, iOS Shortcuts, Telegram integrations, and n8n. Install the PWA over HTTPS. Browsers that support Web Share Target can forward a URL to the installed app, where it is prefilled for review. Support varies by browser and device. The PWA needs a connection to the server to submit or play files.

## Testing and troubleshooting

See [architecture and trade-offs](docs/ARCHITECTURE.md), [troubleshooting](docs/TROUBLESHOOTING.md), and [verification status](docs/TESTING.md).

For the local automated suite, install FFmpeg and FFprobe into PATH and run:

```sh
uv sync --locked
uv run playwright install chromium --only-shell
uv run pytest -q
```

For the production-shaped Docker test, run `sh tests/docker-smoke.sh` on a Linux host with a Docker daemon, Docker Compose v2, and Python 3. The test exercises independent Chromium discovery, NAS bind-mount writes, restart recovery, and storage deferral against its own fixture.

## License

UniversalDL's original source is available under the [MIT License](LICENSE). The [Chromium seccomp profile](deploy/chromium-seccomp.json) adapts [Playwright's profile](https://github.com/microsoft/playwright/blob/ae935a43d9e376e4759548f6b3c6905c7b282333/utils/docker/seccomp_profile.json) under its [Apache 2.0 license](deploy/LICENSE.playwright). It permits Chromium's sandbox to call `chroot` inside its user namespace while the container itself has all capabilities dropped. Runtime dependencies retain their upstream licenses.
