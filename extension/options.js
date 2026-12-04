"use strict";
const form = document.getElementById("config");
const message = document.getElementById("message");

async function save(testOnly) {
  const data = new FormData(form);
  const target = serverURL(data.get("server"));
  const token = data.get("token").trim();
  if (!token) throw new Error("Enter your API token");
  const permission = hostPermission(target);
  if (!await ext.permissions.request({origins: [permission]})) throw new Error("Server access was declined");
  const config = {server: target.origin, token, folder: data.get("folder").trim(),
    quality: data.get("quality") === "" ? null : Number(data.get("quality"))};
  if (testOnly) {
    const response = await request(config, "/api/extension/status");
    if (response.ok !== true) throw new Error("The server did not confirm the connection");
    return "Connection successful";
  }
  const previous = await settings();
  await ext.storage.local.set(config);
  if (previous.server) {
    const old = hostPermission(serverURL(previous.server));
    if (old !== permission) await ext.permissions.remove({origins: [old]});
  }
  return "Settings saved";
}
function run(testOnly) {
  message.textContent = "";
  message.className = "";
  save(testOnly).then(text => {message.textContent = text;}).catch(error => {
    message.textContent = error.message; message.className = "error";
  });
}
form.onsubmit = event => {event.preventDefault(); run(false);};
document.getElementById("test").onclick = () => {if (form.reportValidity()) run(true);};
settings().then(config => {
  for (const key of ["server", "token", "folder", "quality"]) {
    const field = form.elements[key];
    if (!field.value && config[key] != null) field.value = config[key];
  }
});
ext.commands.getAll().then(commands => {
  const current = commands.find(command => command.name === "submit-page")?.shortcut;
  document.getElementById("shortcut").textContent =
    (current ? "Shortcut: " + current + ". " : "No shortcut assigned. ") + "Change it in your browser’s extension shortcuts.";
});
