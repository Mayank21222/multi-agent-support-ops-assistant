#!/usr/bin/env node
// Dependency-free browser smoke test.
//
// It launches the Chrome already installed on the machine, talks to it over the
// DevTools Protocol (Node's built-in WebSocket), and checks the real console:
// the four tabs, a completed refund, the plain-language history, and an approval
// rejection. No Playwright/Puppeteer download is needed.
//
// Usage:
//   SMOKE_BASE=http://127.0.0.1:4173 node frontend/scripts/smoke.mjs
//
// Defaults to the Vite dev server. Set CHROME_PATH if Chrome is not in a
// standard location.

import { spawn } from "node:child_process";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";

const BASE = process.env.SMOKE_BASE ?? "http://127.0.0.1:5173";
const CHROME =
  process.env.CHROME_PATH ??
  [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
  ].find((candidate) => fs.existsSync(candidate));

if (!CHROME) {
  console.error("No Chrome binary found. Set CHROME_PATH and retry.");
  process.exit(2);
}

const profile = fs.mkdtempSync(path.join(os.tmpdir(), "support-ops-smoke-"));

/** Pick a free local port; a fixed port collides on busy runners. */
function freePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address();
      server.close(() => resolve(port));
    });
  });
}

const cdpPort = await freePort();
const chromeLog = [];
const chrome = spawn(
  CHROME,
  [
    "--headless=new",
    `--remote-debugging-port=${cdpPort}`,
    `--user-data-dir=${profile}`,
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-gpu",
    "--disable-dev-shm-usage",
    "--disable-setuid-sandbox",
    "--no-sandbox",
    "about:blank",
  ],
  { stdio: ["ignore", "ignore", "pipe"] },
);
chrome.stderr.on("data", (chunk) => {
  chromeLog.push(chunk.toString());
  if (chromeLog.length > 20) chromeLog.shift();
});
chrome.on("exit", (code) => {
  if (code !== 0 && code !== null) {
    console.error(`Chrome exited with ${code}: ${chromeLog.join("").slice(-2000)}`);
  }
});

const failures = [];
let ws;
let sessionId;
let targetId;

function check(condition, message) {
  if (condition) {
    console.log(`  ok  ${message}`);
    return;
  }
  failures.push(message);
  console.error(`  FAIL ${message}`);
}

async function waitForDevTools() {
  for (let i = 0; i < 200; i += 1) {
    try {
      const response = await fetch(`http://127.0.0.1:${cdpPort}/json/version`);
      if (response.ok) return response.json();
    } catch {
      /* not listening yet */
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(
    `Chrome did not expose DevTools on port ${cdpPort}: ${chromeLog.join("").slice(-2000)}`,
  );
}

let nextId = 1;
const pending = new Map();
const events = new Map();

function send(method, params = {}) {
  const id = nextId++;
  ws.send(JSON.stringify({ id, method, params, sessionId }));
  return new Promise((resolve, reject) => pending.set(id, { resolve, reject }));
}

function once(method) {
  return new Promise((resolve) => {
    const waiters = events.get(method) ?? [];
    waiters.push(resolve);
    events.set(method, waiters);
  });
}

async function evaluate(expression) {
  const result = await send("Runtime.evaluate", {
    expression,
    returnByValue: true,
    awaitPromise: true,
  });
  if (result.exceptionDetails) {
    throw new Error(result.exceptionDetails.text ?? "page evaluation failed");
  }
  return result.result.value;
}

// Hosted model calls can be slower than the local rule-based provider.
async function waitFor(expression, label, timeout = 45000) {
  const start = Date.now();
  while (Date.now() - start < timeout) {
    if (await evaluate(expression)) {
      check(true, label);
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 150));
  }
  let snapshot = "";
  try {
    snapshot = await evaluate(
      "JSON.stringify({ tab: document.querySelector('[role=tab][aria-selected=true]')?.textContent?.trim(), text: document.body.innerText.slice(0, 400) })",
    );
  } catch {
    /* page may be gone */
  }
  check(false, label + (snapshot ? ` — ${snapshot}` : ""));
  throw new Error(`Timed out: ${label}`);
}

async function sendMessage(text) {
  await evaluate(`(() => {
    const area = document.querySelector('.chat-composer textarea');
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
    setter.call(area, ${JSON.stringify(text)});
    area.dispatchEvent(new Event('input', { bubbles: true }));
    return true;
  })()`);
  await evaluate(`(() => {
    const button = [...document.querySelectorAll('.chat-composer button')]
      .find((item) => item.textContent.trim() === 'Send');
    if (!button || button.disabled) throw new Error('Send is not available');
    button.click();
    return true;
  })()`);
}

async function openTab(name) {
  await evaluate(
    `[...document.querySelectorAll('[role="tab"]')].find((tab) => tab.textContent.includes(${JSON.stringify(name)})).click()`,
  );
  await new Promise((resolve) => setTimeout(resolve, 400));
}

// Words that only make sense to an engineer. None of them may reach a screen.
const BANNED_JARGON = [
  "API",
  "Postgres",
  "SQLite",
  "SHARED_DATABASE_URL",
  "serverless",
  "sessionStorage",
  "knowledge-base",
  "checkpoint",
  "endpoint",
  "JSON",
  "instance",
  "backend",
  "frontend",
  "provider",
  "queue",
  "LLM",
  "agent",
  "session",
  "ID",
];

async function checkPlain(label) {
  const found = await evaluate(`(() => {
    const text = document.body.innerText;
    const banned = ${JSON.stringify(BANNED_JARGON)};
    return banned.filter((word) => new RegExp("\\\\b" + word + "\\\\b", "i").test(text));
  })()`);
  check(found.length === 0, `${label}: no technical jargon on screen (${found.join(", ") || "none"})`);
}

async function main() {
  const version = await waitForDevTools();
  ws = new WebSocket(version.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    ws.onopen = resolve;
    ws.onerror = () => reject(new Error("Could not connect to Chrome DevTools"));
  });
  ws.onmessage = (event) => {
    const message = JSON.parse(event.data);
    if (message.id && pending.has(message.id)) {
      const { resolve, reject } = pending.get(message.id);
      pending.delete(message.id);
      message.error ? reject(new Error(JSON.stringify(message.error))) : resolve(message.result);
      return;
    }
    const waiters = events.get(message.method);
    if (waiters) {
      events.delete(message.method);
      for (const resolve of waiters) resolve(message.params);
    }
  };

  ({ targetId } = await send("Target.createTarget", { url: "about:blank" }));
  ({ sessionId } = await send("Target.attachToTarget", { targetId, flatten: true }));
  await send("Page.enable");
  await send("Runtime.enable");
  await send("Emulation.setDeviceMetricsOverride", {
    width: 1440,
    height: 950,
    deviceScaleFactor: 1,
    mobile: false,
  });

  const pageErrors = [];
  ws.addEventListener("message", (event) => {
    const message = JSON.parse(event.data);
    if (message.method === "Runtime.exceptionThrown") {
      pageErrors.push(message.params.exceptionDetails.text);
    }
  });

  const loaded = once("Page.loadEventFired");
  await send("Page.navigate", { url: `${BASE}${BASE.includes("?") ? "&" : "?"}smoke=${Date.now()}` });
  await loaded;

  console.log(`Smoke testing ${BASE}`);
  await waitFor("document.querySelectorAll('[role=\"tab\"]').length === 4", "four tabs render");
  await waitFor("!!document.querySelector('.chat-composer textarea')", "request form renders");
  await checkPlain("request");

  // A completed refund, including the plain-language history.
  await sendMessage("Please refund ₹40 for invoice INV-1002 because I was overcharged.");
  await waitFor(
    "[...document.querySelectorAll('.pill')].some((p) => p.textContent.trim() === 'Done')",
    "small refund completes",
  );
  await evaluate("document.querySelectorAll('.task-details')[0].open = true");
  await waitFor(
    "[...document.querySelectorAll('.history-label')].some((n) => n.textContent.includes('Refund sent'))",
    "history shows the refund step",
  );
  await waitFor(
    "document.body.innerText.includes('was sent') && !document.body.innerText.includes('automatic refund limit')",
    "reply is written in plain language",
  );

  // A high-value refund pauses and can be rejected with no action.
  await sendMessage("Please refund ₹500 for invoice INV-1001 because I was double charged.");
  await waitFor(
    "[...document.querySelectorAll('.pill')].some((p) => p.textContent.trim() === 'Needs approval')",
    "large refund waits for approval",
  );
  // The badge must not depend on the server instance listing the approval:
  // the conversation is a second source of truth. Block that endpoint, press
  // Refresh, and the badge should still report the pending decision.
  const badgeBefore = await evaluate(
    "parseInt(document.querySelector('#nav-approvals .nav-badge')?.textContent ?? '0', 10) || 0",
  );
  check(badgeBefore >= 1, "approval badge shows the pending decision");
  await send("Network.enable");
  await send("Network.setBlockedURLs", { urls: ["*approvals/pending*"] });
  await evaluate(
    "[...document.querySelectorAll('.head-actions button')].find((b) => b.textContent.trim() === 'Refresh').click()",
  );
  await new Promise((resolve) => setTimeout(resolve, 1200));
  const badgeAfter = await evaluate(
    "parseInt(document.querySelector('#nav-approvals .nav-badge')?.textContent ?? '0', 10) || 0",
  );
  check(badgeAfter >= 1, "badge survives a server that cannot list approvals");
  await send("Network.setBlockedURLs", { urls: [] });

  await openTab("Approvals");
  await waitFor("!!document.querySelector('.approval')", "approvals tab lists the request");
  await waitFor(
    `(() => {
      const facts = [...document.querySelectorAll('.approval-facts dt')]
        .map((node) => node.textContent.trim().toLowerCase());
      return document.body.innerText.toLowerCase().includes('reason:') && facts.includes('approval needed over');
    })()`,
    "approval explains why it exists",
  );
  await checkPlain("approvals");

  const rejected = await evaluate(`(() => {
    const button = [...document.querySelectorAll('.approval button')]
      .find((item) => item.textContent.trim() === 'Reject');
    if (!button) return false;
    button.click();
    return true;
  })()`);
  check(rejected, "reject control is available");
  await waitFor(
    "[...document.querySelectorAll('.toast')].some((t) => t.textContent.toLowerCase().includes('declined'))",
    "rejection is confirmed and says no money was sent",
  );

  await openTab("Activity");
  await waitFor(
    "document.body.innerText.toLowerCase().includes('decisions made') && !!document.querySelector('.activity-item')",
    "activity records the request and decision",
  );
  await waitFor(
    "['declined', 'rejected'].some((word) => document.body.innerText.toLowerCase().includes(word))",
    "activity shows the declined outcome",
  );
  await checkPlain("activity");

  // Earlier saved requests are opt-in, and the control must say what it does.
  const toggled = await evaluate(`(() => {
    const button = document.querySelector('.toolbar-toggle');
    if (!button || !button.textContent.includes('Show earlier requests')) return false;
    button.click();
    return true;
  })()`);
  check(toggled, "activity offers earlier saved requests");
  await waitFor(
    "document.querySelector('.toolbar-toggle')?.getAttribute('aria-pressed') === 'true'",
    "earlier requests can be shown",
  );
  await checkPlain("activity with earlier requests");

  await openTab("Guide");
  await waitFor("document.body.innerText.includes('How it works, step by step')", "guide tab renders");
  await checkPlain("guide");

  // A general question must take the Support specialist branch of the
  // seven-step workflow, not be answered by the supervisor behind the scenes.
  await openTab("New request");
  await sendMessage("What are your support hours?");
  await waitFor(
    "document.body.innerText.includes(\"don't have verified support hours\")",
    "a general question is answered",
  );
  await evaluate(
    "[...document.querySelectorAll('.task-details')].forEach((node) => (node.open = true))",
  );
  const supportStage = await evaluate(
    "[...document.querySelectorAll('.pipeline-label')].some((n) => n.textContent.trim() === 'Support team')",
  );
  check(supportStage, "the general question is handled by the Support team");
  const sourceShown = await evaluate(
    "[...document.querySelectorAll('.history-label')].some((n) => n.textContent.startsWith('Support answered from'))",
  );
  check(sourceShown, "the Support reply says where its answer came from");
  await checkPlain("general question");

  // True phone width: no horizontal overflow.
  await send("Emulation.setDeviceMetricsOverride", {
    width: 390,
    height: 844,
    deviceScaleFactor: 2,
    mobile: true,
  });
  await new Promise((resolve) => setTimeout(resolve, 500));
  const overflow = await evaluate(
    "({ doc: document.documentElement.scrollWidth, inner: window.innerWidth })",
  );
  check(overflow.doc <= overflow.inner, `no horizontal overflow at 390px (${overflow.doc})`);

  check(pageErrors.length === 0, `no uncaught page errors (${pageErrors.join("; ") || "none"})`);
}

try {
  await main();
} catch (error) {
  failures.push(error.message);
  console.error(error);
} finally {
  try {
    if (targetId) await send("Target.closeTarget", { targetId });
  } catch {
    /* browser may already be gone */
  }
  ws?.close();
  chrome.kill("SIGTERM");
  // Chrome can keep writing its profile for a moment after SIGTERM.
  await new Promise((resolve) => setTimeout(resolve, 500));
  try {
    fs.rmSync(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
  } catch {
    /* a leftover temp profile is harmless and the OS cleans it up */
  }
}

if (failures.length > 0) {
  console.error(`\nSmoke test failed (${failures.length}):`);
  for (const failure of failures) console.error(` - ${failure}`);
  process.exit(1);
}
console.log("\nSmoke test passed.");
