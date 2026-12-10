// Send pages saved to the reading list to Imladris whenever the list changes,
// when Brave starts, and once a day, so a failed send is retried.
// Every attempt calls Imladris, even with no pages, so the server's log shows
// each day the extension ran. The last attempt is kept in `lastRun` for the
// options page, and the toolbar badge shows "!" while it is a failure.
// Only pages saved after `sentThrough` are sent: sending a page again with only
// its title would make that row the latest version and hide its fetched text.
const DAILY = "daily-send";

let pending = Promise.resolve();

function item(entry) {
  const saved = new Date(entry.creationTime).toISOString();
  return {
    source: "web",
    source_id: entry.url,
    author: "other",
    // A saved page rarely says when it was published; the save time stands in.
    at: saved,
    seen_at: saved,
    title: entry.title || null,
    url: entry.url,
    text: entry.title || entry.url,
    raw: entry,
  };
}

async function append(url, token, items) {
  const response = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
      Accept: "application/json, text/event-stream",
    },
    body: JSON.stringify({
      jsonrpc: "2.0",
      id: 1,
      method: "tools/call",
      params: { name: "append", arguments: { items } },
    }),
  });
  if (!response.ok) {
    throw new Error(`Imladris answered HTTP ${response.status}`);
  }
  const reply = await response.json();
  if (reply.error || reply.result?.isError) {
    throw new Error(`Imladris refused the pages: ${JSON.stringify(reply.error ?? reply.result.content)}`);
  }
  return reply.result.structuredContent;
}

async function sendNew() {
  const { url, token, sentThrough } = await chrome.storage.local.get(["url", "token", "sentThrough"]);
  if (!url || !token || sentThrough === undefined) {
    throw new Error("Imladris is not set up; open the extension's options");
  }
  const entries = (await chrome.readingList.query({})).filter((e) => e.creationTime > sentThrough);
  const result = await append(url, token, entries.map(item));
  if (entries.length > 0) {
    await chrome.storage.local.set({
      sentThrough: Math.max(...entries.map((e) => e.creationTime)),
    });
  }
  return { sent: entries.length, ...result };
}

async function record(trigger, outcome) {
  const lastRun = { at: new Date().toISOString(), trigger, ...outcome };
  await chrome.storage.local.set({ lastRun });
  await chrome.action.setBadgeText({ text: outcome.error ? "!" : "" });
  await chrome.action.setBadgeBackgroundColor({ color: "#c00" });
}

// Serialize sends so two never read the same `sentThrough`.
function sendSoon(trigger) {
  pending = pending
    .then(sendNew)
    .then(
      (result) => record(trigger, result),
      (error) => record(trigger, { error: String(error.message ?? error) }),
    )
    .catch((error) => console.error(error));
}

// Alarms may not survive a browser restart, so recreate a missing one.
async function ensureDailyAlarm() {
  if (!(await chrome.alarms.get(DAILY))) {
    await chrome.alarms.create(DAILY, { periodInMinutes: 24 * 60 });
  }
}

chrome.runtime.onInstalled.addListener(() => {
  ensureDailyAlarm();
  sendSoon("install");
});
chrome.runtime.onStartup.addListener(() => {
  ensureDailyAlarm();
  sendSoon("startup");
});
chrome.alarms.onAlarm.addListener(() => sendSoon("daily"));
chrome.readingList.onEntryAdded.addListener(() => sendSoon("page saved"));
chrome.runtime.onMessage.addListener((message) => {
  if (message === "settings-saved") {
    sendSoon("settings saved");
  }
});
