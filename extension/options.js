const form = document.getElementById("form");
const status = document.getElementById("status");
const lastRun = document.getElementById("last-run");

function showLastRun(run) {
  if (!run) {
    return;
  }
  const outcome = run.error
    ? `failed: ${run.error}`
    : `sent ${run.sent} pages; Imladris added ${run.added} and skipped ${run.skipped}`;
  lastRun.textContent = `${run.at} (${run.trigger}): ${outcome}`;
}

chrome.storage.local.get("lastRun").then(({ lastRun }) => showLastRun(lastRun));
chrome.storage.onChanged.addListener((changes) => showLastRun(changes.lastRun?.newValue));

chrome.storage.local.get(["url", "token", "sentThrough"]).then(({ url, token, sentThrough }) => {
  form.url.value = url ?? "";
  form.token.value = token ?? "";
  form.since.value = sentThrough === undefined ? "" : new Date(sentThrough).toISOString();
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const url = new URL(form.url.value.trim());
  const since = Date.parse(form.since.value.trim());
  if (Number.isNaN(since)) {
    status.textContent = "The time is not ISO 8601, such as 2026-12-03T03:09:36.485Z.";
    return;
  }
  // Ask for access to this one origin only; the click is the user gesture it needs.
  if (!(await chrome.permissions.request({ origins: [`${url.origin}/*`] }))) {
    status.textContent = "Brave did not grant access to the Imladris URL.";
    return;
  }
  await chrome.storage.local.set({ url: url.href, token: form.token.value.trim(), sentThrough: since });
  await chrome.runtime.sendMessage("settings-saved");
  status.textContent = "Saved. The result appears under Last run.";
});
