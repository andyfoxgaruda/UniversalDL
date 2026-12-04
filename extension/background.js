"use strict";
async function sendWithNotice(urls) {
  try {
    const result = await submit(urls);
    await showNotice(result.queued ? "UniversalDL" : "Already submitted", summary(result));
    return {ok: true, message: summary(result)};
  } catch (error) {
    await showNotice("Could not submit to UniversalDL", error.message);
    return {ok: false, message: error.message};
  }
}
async function showNotice(title, message) {
  try {
    await ext.notifications.create({type:"basic", iconUrl: ext.runtime.getURL("icon.png"), title, message});
  } catch {
    // Operating system notification preferences do not change submission results.
  }
}

ext.runtime.onInstalled.addListener(() => {
  ext.contextMenus.removeAll().then(() => {
    ext.contextMenus.create({id: "udl-page", title: "Download with UniversalDL", contexts: ["all"],
      documentUrlPatterns: ["http://*/*", "https://*/*"]});
    ext.contextMenus.create({id: "udl-link", title: "Send link to UniversalDL", contexts: ["link"],
      targetUrlPatterns: ["http://*/*", "https://*/*"]});
  });
});
ext.contextMenus.onClicked.addListener((info, tab) => {
  if (info.menuItemId === "udl-page") sendWithNotice([tab?.url || info.pageUrl]);
  if (info.menuItemId === "udl-link") sendWithNotice([info.linkUrl]);
});
ext.commands.onCommand.addListener(async command => {
  if (command === "submit-page") {
    const [tab] = await ext.tabs.query({active: true, lastFocusedWindow: true});
    await sendWithNotice([tab?.url]);
  }
});
ext.runtime.onMessage.addListener((message, sender, reply) => {
  if (sender.id !== ext.runtime.id || message?.type !== "submit" || !Array.isArray(message.urls)) return false;
  sendWithNotice(message.urls).then(reply);
  return true;
});
