# Architecture

| Service | Role and access |
| --- | --- |
| Web | FastAPI, static frontend, session and API secrets, optional Telegram, shared SQLite and media binds |
| Worker | Persistent queue, extractors, scoped HTTP fetches, remuxing, shared SQLite and media binds, internal-only Docker network |
| Browser | Playwright and sandboxed non-root Chromium, isolated contexts, internal-only Docker network, zero data and media mounts |
| Egress | Connects the internal worker network to public HTTP(S), validates every destination at socket creation, no application mounts |

In the optional Gluetun configuration, egress shares the existing VPN container's network namespace. A bridge on the internal network forwards HTTP proxy requests over a shared Unix socket. Egress checks Gluetun's loopback health endpoint before resolving or dialing and sends DNS queries to Gluetun's loopback resolver. Public-address validation still runs, and neither the worker nor the browser gains a direct route.

The database uses WAL. Job claims use a write transaction, and a single worker service owns restart recovery. Increase downloader and browser concurrency through Settings. Keep one worker container per database. The worker reports active tasks to the database, bounds retries and timeouts, and respects storage availability during transfer. Active jobs are requeued on restart, with pending pause and cancel commands applied on recovery.

Progressive files are streamed to the media volume. A response with a strong ETag or Last-Modified and working Range support can resume after interruption. The worker demuxes or copies tracks where needed, verifies the result with FFprobe, hashes the output, and publishes it with an atomic, non-overwriting hard link on the same Btrfs volume. SQLite stores the intended output path before publication so a restart between publication and the database commit can recover it. Bytes are never staged on the SSD. A matching completed fingerprint prevents duplicate media. Partial files for deleted jobs are reaped after they age out.

## Discovery and downloading

Direct detection checks media signatures and manifest bodies. Static discovery scans HTML, player configurations, structured data and a bounded number of nested frames and scripts. yt-dlp and Streamlink contribute normalized sources, which are independently probed. Chromium isolates a fresh browser for each scan and observes DOM media, frames, common player interfaces, fetch/XHR, response headers, small response bodies, and MediaSource/blob activity. Automatic mode conditionally launches Chromium and can return to it if lightweight methods found a candidate that fails to download. Deep and analysis modes run wider searches within their limits.

Candidates are ranked using validation, confidence, resolution, audio, duration, and advertisement and segment heuristics. Browser authorization headers and cookies are scoped to their origin for relay and fetch redirects. The API omits candidate URLs and download headers from logs and candidate responses. The original submitted webpage URL is displayed only in the authenticated job detail.

When a progressive source has no resolution metadata, a bounded FFprobe request measures its dimensions and track metadata before selection. Best available is the default. A configured quality cap still applies when a source within the cap is available.

FFmpeg is the primary HLS/DASH downloader and remuxer. Its local relay rewrites the manifests to scope credentials, recheck encryption, and fetch segments through the restricted proxy. The relay supports ordinary HLS media and master playlists, HLS alternate audio, and common DASH SegmentTemplate and SegmentList forms. For failed adaptive sessions, N_m3u8DL-RE can attempt a bounded remux through the same relay. App-managed HTTP is the aria2 equivalent for progressive files. Native extractor download modes are omitted so manifest, storage, and credential policies apply to all download routes.

Lux and You-Get were evaluated as site-specific tools. This build omits both because their supported-site lists overlap the installed extractors and broader coverage comes from the generic browser pipeline. See [Lux](https://github.com/iawia002/lux) and [You-Get](https://github.com/soimort/you-get). See also [Playwright container security](https://playwright.dev/docs/docker), [FFmpeg protocols](https://ffmpeg.org/ffmpeg-protocols.html), and [the bundled N_m3u8DL-RE release](https://github.com/nilaoda/N_m3u8DL-RE/releases/tag/v0.6.0-beta).

## Boundaries and limitations

- The proxy supports public HTTP and HTTPS on ports 80 and 443. It validates DNS answers and connects to the checked numeric address. Worker and browser containers have no public route beyond this proxy. A proxy that resolves and connects on the stack's behalf would weaken that boundary, so upstream proxy chaining is unsupported. Compose exposes the restricted subnet and bound proxy IP as deployment settings.
- DRM and encrypted streams are rejected when encryption is observed. A browser blob itself is never downloaded. A source still needs an independently retrievable supported stream. Sites requiring interactive sign-in, CAPTCHA, proprietary transport, browser-only decryption or authenticated POST media endpoints can fail.
- Browser response body inspection covers bounded responses with a known size; large bodies and some chunked JSON are discovered from network metadata and client-side hints. Interception does not record network response bodies to disk.
- Ad and primary-video identification is heuristic. Review and select candidates when the automatic choice is wrong. Media URLs may expire between analysis and selection. Run a fresh analysis to refresh them.
- The DASH relay selects the first available declared BaseURL at each level. Specialized MPDs with remote XML periods, rotating signed segment credentials or novel transport features may fail. Separate alternate HLS subtitle playlists are not retained by the primary variant router. Embedded compatible subtitle streams can be copied into MKV; MP4 output skips subtitles when remuxing.
- Source quality is constrained by exposed renditions. The adaptive fallback may choose a different available quality. No transcoding is performed to force codec compatibility. Browser preview depends on the browser's container and codec support.
- Progressive downloads resume with compatible range support and an entity validator. HLS and DASH recordings restart when interrupted. Low-resource mode blocks images and fonts during Chromium scans. Normal mode allows images for sites relying on them.
