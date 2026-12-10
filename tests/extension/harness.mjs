// Runs extension/background.js with a fake chrome API against a running Imladris.
// Usage: node harness.mjs background.js <Imladris URL> <write token>
import fs from "node:fs";
const listeners = {};
const ev = (n) => ({ addListener: (f) => (listeners[n] = f) });
const storage = {};
let list = [];
globalThis.chrome = {
  storage: { local: { get: async (ks) => Object.fromEntries(ks.filter((k) => k in storage).map((k) => [k, storage[k]])), set: async (o) => Object.assign(storage, o) } },
  readingList: { query: async () => list, onEntryAdded: ev("added") },
  alarms: { get: async () => null, create: async () => {}, onAlarm: ev("alarm") },
  runtime: { onInstalled: ev("installed"), onStartup: ev("startup"), onMessage: ev("message") },
  action: { setBadgeText: async ({ text }) => (badge = text), setBadgeBackgroundColor: async () => {} },
};
let badge = "";
const errors = [];
console.error = (e) => errors.push(String(e));
eval(fs.readFileSync(process.argv[2], "utf8") + "\nglobalThis.flush = () => pending;");
const step = async (name, fire) => { fire(); await flush(); const { at, ...run } = storage.lastRun; console.log(name, JSON.stringify({ sentThrough: storage.sentThrough, run, badge, errors: errors.splice(0) })); };
const t = (s) => Date.parse(s);
list = [
  { url: "https://old.example/", title: "Old", creationTime: t("2026-12-01T00:00:00Z"), lastUpdateTime: 0, hasBeenRead: false },
  { url: "https://new.example/", title: "New", creationTime: t("2026-12-05T00:00:00Z"), lastUpdateTime: 0, hasBeenRead: false },
];
await step("1 not set up:", () => listeners.installed());
Object.assign(storage, { url: process.argv[3], token: "wrong", sentThrough: t("2026-12-03T03:09:36.485Z") });
await step("2 bad token:", () => listeners.message("settings-saved"));
storage.token = process.argv[4];
await step("3 sends new only:", () => listeners.message("settings-saved"));
await step("4 again, nothing:", () => listeners.alarm());
list.push({ url: "https://untitled.example/", title: "", creationTime: t("2026-12-07T00:00:00Z"), lastUpdateTime: 0, hasBeenRead: false });
await step("5 one more:", () => listeners.added());
