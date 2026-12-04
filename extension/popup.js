"use strict";
const by = id => document.getElementById(id);
let dashboardURL;
function display(text, bad = false) {
  by("message").textContent = text;
  by("message").classList.toggle("error", bad);
}
async function send(values) {
  const result = await ext.runtime.sendMessage({type: "submit", urls: values});
  display(result.message, !result.ok);
  if (result.ok) await refresh();
}
function run(button, action) {
  button.disabled = true;
  Promise.resolve().then(action).catch(error => display(error.message, true))
    .finally(() => { button.disabled = false; });
}
by("download").onclick = event => run(event.currentTarget, async () => {
  const [tab] = await ext.tabs.query({currentWindow: true, active: true});
  await send([tab?.url]);
});
by("tabs").onclick = async event => {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    if (!await ext.permissions.request({permissions: ["tabs"]})) throw new Error("Tab access was declined");
    const tabs = await ext.tabs.query({currentWindow: true, highlighted: true});
    await send(tabs.map(tab => tab.url));
  } catch (error) {
    display(error.message, true);
  } finally { button.disabled = false; }
};
by("settings").onclick = event => { event.preventDefault(); ext.runtime.openOptionsPage(); };
by("dashboard").onclick = event => run(event.currentTarget, async () => {
  const config = await settings();
  if (!config.server) return ext.runtime.openOptionsPage();
  await ext.tabs.create({url: serverURL(dashboardURL || config.server).href});
});

let refreshing = false;
async function refresh() {
  if (refreshing) return;
  refreshing = true;
  const list = by("jobs");
  try {
    const data = await request(await settings(), "/api/extension/status");
    dashboardURL = data.dashboard_url;
    list.replaceChildren();
    for (const job of data.jobs) {
      const row = document.createElement("li");
      const title = document.createElement("strong");
      const state = document.createElement("small");
      title.textContent = job.title || "Untitled download";
      state.textContent = job.state.replaceAll("_", " ");
      row.append(title, state);
      if (Number.isFinite(job.progress)) {
        const bar = document.createElement("progress");
        bar.max = 1;
        bar.value = job.progress;
        bar.setAttribute("aria-label", "Download progress");
        const percent = document.createElement("span");
        percent.textContent = Math.round(job.progress * 100) + "%";
        row.append(bar, percent);
      }
      list.append(row);
    }
    if (!data.jobs.length) list.append(Object.assign(document.createElement("li"), {textContent: "No active downloads"}));
  } catch (error) {
    list.replaceChildren(Object.assign(document.createElement("li"), {textContent: error.message}));
  } finally { refreshing = false; }
}
refresh();
setInterval(refresh, 3000);
