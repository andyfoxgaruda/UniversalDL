# Browser extension and reverse proxy

Use the extension with a UniversalDL server built from this revision. Existing servers can keep their same data volume and download directory. The server creates the extension-token table when it starts.

## Install

Download the ZIP for your browser under **Settings → Browser extension tokens**. For a source checkout, `python extension/package.py` builds ZIPs and unpacked directories under `dist/`.

| Browser | Manual install |
| --- | --- |
| Chrome | Unzip the Chromium ZIP, open `chrome://extensions`, enable Developer mode, select **Load unpacked**, and choose the folder containing `manifest.json`. |
| Edge | Use the Chromium ZIP with `edge://extensions` → Developer mode → **Load unpacked**. |
| Brave | Use the Chromium ZIP with `brave://extensions` → Developer mode → **Load unpacked**. |
| Firefox | Open `about:debugging#/runtime/this-firefox`, choose **Load Temporary Add-on**, and select the Firefox ZIP. Repeat after restarting Firefox. A persistent install in release Firefox requires Mozilla signing. [Mozilla temporary install instructions](https://extensionworkshop.com/documentation/develop/temporary-installation-in-firefox/) |

1. Sign in to your UniversalDL dashboard and create a token under **Settings → Browser extension tokens**. Copy it when it appears.
2. Open the extension’s Settings. Enter the server origin, such as `https://downloads.example.com` or `http://192.168.1.10:8787` on a trusted LAN. Use the final HTTPS origin when a reverse proxy redirects HTTP. Paste your token, save settings, and allow access to the specified server. Use **Test connection** to verify the token.
3. Click **Download this page**. Use **Download with UniversalDL** from the page context menu or **Send link to UniversalDL** from a link context menu. For multiple tabs, multi-select tabs in the same window and use **Send selected tabs**. This feature requests optional access to read those tabs' URLs.
4. The default shortcut is **Alt+Shift+U** where available. To change it, use `chrome://extensions/shortcuts`, `edge://extensions/shortcuts`, `brave://extensions/shortcuts`, or Firefox's `about:addons` gear menu → **Manage Extension Shortcuts**. The extension's Settings page shows the current binding.

The popup lists the newest active entries and updates progress every few seconds while open. Use **Dashboard** to manage the full queue. Quality and relative output folder can be set once in the extension options or left at the server defaults.

The add-on sends URLs and download preferences. It does not read page contents, cookies, or history. It stores the server address and token in local extension storage, outside browser sync. Browser local extension storage is not an OS keychain. Use a scoped extension token rather than an administrator API token. Scoped tokens support URL submission and active job status and can be revoked independently. Existing administrator API tokens still work.

## Nginx Proxy Manager

Use a dedicated hostname, such as `downloads.example.com`. This setup serves UniversalDL at the origin root.

1. Point the hostname at Nginx Proxy Manager (NPM). In **Hosts → Proxy Hosts → Add Proxy Host**, set **Domain Names** to your hostname, **Scheme** to `http`, **Forward Hostname / IP** to the Debian server's private IP, and **Forward Port** to `8787`. When NPM can reach the UniversalDL container through a shared Docker network, its reachable service name works instead. If UniversalDL shares Gluetun's network stack, forward to the host port published by Gluetun or to Gluetun's reachable service name. [NPM Docker networking instructions](https://nginxproxymanager.com/advanced-config/)
2. On the **SSL** tab, choose or request a certificate for that hostname and enable **Force SSL**. Keep the upstream scheme as HTTP unless you have independently configured upstream TLS.
3. On the **Advanced** tab, add:

   ```nginx
   proxy_buffering off;
   proxy_read_timeout 300s;
   ```

   SSE uses ordinary HTTP, so WebSockets Support is optional. Leave the default Host, X-Forwarded-Proto and X-Forwarded-For forwarding in place. NPM's stock [proxy configuration](https://github.com/NginxProxyManager/nginx-proxy-manager/blob/develop/docker/rootfs/etc/nginx/conf.d/include/proxy.conf) supplies those headers. Avoid a proxy access list that requires a second Authorization header on this host. The extension uses that header for its UniversalDL bearer token.
4. Set `UDL_TRUSTED_PROXIES` in the UniversalDL service environment to the IP or CIDR of NPM **as seen by UniversalDL**, such as `172.30.0.5`. For the single-container Compose add it under the service's `environment:`. For the multi-service Compose set it in the stack's environment variables. Leave it empty for direct access. This setting determines who can forward the client IP and HTTPS scheme. The application marks session cookies Secure for trusted HTTPS requests. Optionally enforce Secure cookies with `UDL_SECURE_COOKIE=1` for an HTTPS-only deployment, and set `UDL_ALLOWED_HOSTS=downloads.example.com` or include your LAN hostname if you still use direct access.
5. Optionally set `UDL_PUBLIC_URL=https://downloads.example.com` in the same service environment. The extension's **Dashboard** button then uses that address, even when it submits through a LAN address. Apply the stack changes and visit `https://downloads.example.com/health`. It should return `{"ok":true}`. Sign in to the dashboard, test the extension using the HTTPS URL, and submit a fixture video. In browser developer tools, the authenticated `/api/stream` request should remain open and emit change events as the queue updates.

When setting up DNS or certificates, use addresses and certificate settings appropriate to your own network. Pass through the UniversalDL cookie and Authorization header so that it can authenticate the dashboard and the extension independently.
