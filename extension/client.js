"use strict";
const ext = globalThis.browser || globalThis.chrome;

function serverURL(value) {
  const target = new URL(value.trim());
  if (!["http:", "https:"].includes(target.protocol) || target.username || target.password ||
      target.pathname !== "/" || target.search || target.hash) {
    throw new Error("Enter a server origin, such as https://downloads.example.com");
  }
  return target;
}

function hostPermission(server) {
  return server.protocol + "//" + server.hostname + "/*";
}

async function settings() {
  const data = await ext.storage.local.get(["server", "token", "quality", "folder"]);
  return data;
}

async function request(config, path, body) {
  if (!config.server || !config.token) throw new Error("Set up your server and API token first");
  const server = serverURL(config.server);
  let response;
  try {
    response = await fetch(new URL(path, server), {
      method: body ? "POST" : "GET",
      headers: {"Authorization": "Bearer " + config.token, ...(body ? {"Content-Type": "application/json"} : {})},
      body: body ? JSON.stringify(body) : undefined,
      credentials: "omit", redirect: "error", cache: "no-store", signal: AbortSignal.timeout(10000),
    });
  } catch {
    throw new Error("Cannot reach the server. Check the URL, certificate, and extension site access.");
  }
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    const message = typeof data?.detail === "string" ? data.detail : null;
    throw new Error(message || "Server returned HTTP " + response.status);
  }
  return data;
}

async function submit(urls) {
  const config = await settings();
  const valid = [...new Set(urls.filter(url => typeof url === "string" && /^https?:\/\//i.test(url)))];
  if (!valid.length) throw new Error("Open an HTTP or HTTPS webpage first");
  if (valid.length > 30) throw new Error("Select at most 30 tabs per submission");
  const body = {urls: valid};
  if (Number.isInteger(config.quality)) body.quality = config.quality;
  if (config.folder) body.folder = config.folder;
  const result = await request(config, "/api/jobs", body);
  if (!Array.isArray(result.jobs)) throw new Error("The server did not return a job list");
  const duplicates = result.jobs.filter(job => job.duplicate).length;
  const queued = result.jobs.length - duplicates;
  return {queued, duplicates};
}

function summary({queued, duplicates}) {
  return [queued && (queued === 1 ? "1 download queued" : queued + " downloads queued"),
    duplicates && (duplicates === 1 ? "1 already in the queue or history" : duplicates + " already in the queue or history")]
    .filter(Boolean).join(" · ");
}
