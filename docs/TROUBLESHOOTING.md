# Troubleshooting

## The worker is unavailable

Open Diagnostics and inspect the worker heartbeat and database health. Check the stack container logs:

```sh
docker compose ps
docker compose logs --tail=100 worker browser egress
```

If SQLite cannot open the database, verify the SSD Docker volume and the application UID. Stop other workers that share the same database. If the restricted network overlaps an existing network, choose an unused subnet and an address within it for `UDL_RESTRICTED_SUBNET` and `UDL_PROXY_IP`, then recreate the stack.

## The job is waiting for storage

Check `findmnt --mountpoint /mnt/media`, run `sh deploy/check-mount.sh` with the expected marker value exported, and check the configured free-space threshold. Verify permissions using the configured UID and GID. Do not create the downloads directory until the HDD has mounted. If the HDD disconnected or remounted after Docker started, recreate the two services holding the bind mount:

```sh
docker compose up -d --force-recreate web worker
```

## Chromium cannot launch

Check the browser container log, the Docker seccomp profile path, and support for unprivileged user namespaces in the Debian kernel. Check container memory, process limits, and shared memory availability. The default uses one browser job at a time and blocks font and image requests in low-resource mode. Try Normal mode for a site whose player expects those resources.

## No video was saved

Chromium blocks requests to known ad hosts and clearly marked ad media. Automatic downloads also skip validated sources with recognizable ad URLs. If the only sources look like ads, the job stops and explains why. Ads delivered as part of the main stream or from indistinguishable URLs can still slip through.

When an HTTP download drops partway through, UniversalDL retries the same quality before trying a lower one. It resumes from the saved byte offset when the server supports ranges and supplies an ETag or Last-Modified validator. If the server rejects resume or the URL expires, the job log shows the failure. The retry limit is configurable in Settings.

The HTTPS proxy's idle timeout applies to the whole tunnel. A large video can keep streaming after two minutes even when the downloader sends no additional data upstream.

Open the job and review its extraction log. **Analyze only** and the Diagnostics test reveal engine responses, validation outcomes, and protected streams. Try Deep discovery or Chromium for pages that play media after JavaScript or inside embedded players. Select a validated candidate manually if the ranking picked an advertisement or a silent stream. A session requirement may need an authorized cookie file.

If FFmpeg cannot remux a particular codec into MP4, select MKV or Source. Review Diagnostics for engine versions and startup status. DRM, unsupported encrypted manifests, protected keys, and unsupported transports are reported without attempting circumvention. Job logs and the copy-report controls omit candidate URLs and request credentials.

## The saved file won't play in the browser

Browser playback depends on its codec and container support. Use **Save a copy** to open it in a native player. MP4 playback typically works for compatible H.264/AAC sources. Remuxing preserves original codecs, so changing the container alone does not convert an incompatible codec.
