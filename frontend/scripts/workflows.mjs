#!/usr/bin/env node
// End-to-end workflow verification for the support console.
//
// Fixed synthetic data, a fresh browser profile and a fresh backend database.
// Every user-facing workflow is driven through the real UI and captured as a
// screenshot. Reuses the dependency-free Chrome DevTools Protocol harness from
// smoke.mjs, so no Playwright/Puppeteer download is needed.
//
// Usage (backend on :8000, Vite on :5173):
//   node frontend/scripts/workflows.mjs
//
// Screenshots are written to var/wf-screens/ (or WORKFLOW_SHOTS).

import { spawn } from "node:child_process";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const BASE = process.env.WORKFLOW_BASE ?? "http://127.0.0.1:5173";
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const SHOTS = process.env.WORKFLOW_SHOTS ?? path.join(ROOT, "var/wf-screens");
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

fs.mkdirSync(SHOTS, { recursive: true });
const profile = fs.mkdtempSync(path.join(os.tmpdir(), "support-ops-workflows-"));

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
  throw new Error(`Chrome did not expose DevTools: ${chromeLog.join("").slice(-2000)}`);
}

let nextId = 1;
const pending = new Map();

function send(method, params = {}) {
  const id = nextId++;
  ws.send(JSON.stringify({ id, method, params, sessionId }));
  return new Promise((resolve, reject) => pending.set(id, { resolve, reject }));
}

async function evaluate(expression) {
  const result = await send("Runtime.evaluate", {
    expression,
    returnByValue: true,
    awaitPromise: true,
  });
  if (result.exceptionDetails) {
    const detail =
      result.exceptionDetails.exception?.description ?? result.exceptionDetails.text;
    throw new Error(detail ?? "page evaluation failed");
  }
  return result.result.value;
}

async function waitFor(expression, label, timeout = 30000) {
  const start = Date.now();
  while (Date.now() - start < timeout) {
    if (await evaluate(expression)) {
      check(true, label);
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 120));
  }
  let snapshot = "";
  try {
    snapshot = await evaluate(
      "JSON.stringify({ tab: document.querySelector('[role=tab][aria-selected=true]')?.textContent?.trim(), text: document.body.innerText.slice(0, 500) })",
    );
  } catch {
    /* page may be gone */
  }
  check(false, label + (snapshot ? ` — ${snapshot}` : ""));
  throw new Error(`Timed out: ${label}`);
}

async function pause(ms = 250) {
  await new Promise((resolve) => setTimeout(resolve, ms));
}

async function shot(name) {
  const { data } = await send("Page.captureScreenshot", { format: "png" });
  const file = path.join(SHOTS, name);
  fs.writeFileSync(file, Buffer.from(data, "base64"));
  console.log(`  shot ${file}`);
  return file;
}

async function setValue(selector, value, index = 0) {
  const missing = JSON.stringify(`missing ${selector}[${index}]`);
  return evaluate(`(() => {
    const nodes = [...document.querySelectorAll(${JSON.stringify(selector)})];
    const node = nodes[${index}];
    if (!node) throw new Error(${missing} + ' — inputs: ' + [...document.querySelectorAll('input,textarea')].map((n) => n.getAttribute('placeholder') + '/' + n.getAttribute('aria-label')).join(', '));
    const proto = node.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(node, ${JSON.stringify(value)});
    node.dispatchEvent(new Event('input', { bubbles: true }));
    return true;
  })()`);
}

async function setCustomer(id) {
  await setValue(".chat-context input", id, 0);
}

async function sendMessage(text) {
  await setValue(".chat-composer textarea", text);
  await evaluate(`(() => {
    const button = [...document.querySelectorAll('.chat-composer button')]
      .find((item) => item.textContent.trim() === 'Send');
    if (!button || button.disabled) throw new Error('Send is not available');
    button.click();
    return true;
  })()`);
}

/** Send one message and wait for its own new card, not the previous reply. */
async function sendAndWait(text, label) {
  const before = await threadCount();
  await sendMessage(text);
  await waitFor(
    `document.querySelectorAll('.chat-bubble.chat-assistant').length === ${before + 1}`,
    "request is added to the conversation",
  );
  await waitStatus(label);
}

async function clearToasts() {
  await evaluate("document.querySelectorAll('.toast-close').forEach((button) => button.click())");
  await pause(200);
}

async function clickText(selector, text) {
  return evaluate(`(() => {
    const node = [...document.querySelectorAll(${JSON.stringify(selector)})]
      .find((item) => item.textContent.trim() === ${JSON.stringify(text)});
    if (!node) throw new Error('missing control: ' + ${JSON.stringify(text)});
    node.click();
    return true;
  })()`);
}

async function openTab(name) {
  await evaluate(
    `[...document.querySelectorAll('[role="tab"]')].find((tab) => tab.textContent.includes(${JSON.stringify(name)})).click()`,
  );
  await pause(450);
}

async function waitStatus(label) {
  await waitFor(
    `(() => {
      const cards = [...document.querySelectorAll('.chat-bubble.chat-assistant')];
      const card = cards[cards.length - 1];
      return card?.querySelector('.pill')?.textContent.trim() === ${JSON.stringify(label)};
    })()`,
    `latest request is ${label}`,
  );
}

async function lastReply() {
  return evaluate(`(() => {
    const cards = [...document.querySelectorAll('.chat-bubble.chat-assistant')];
    return cards[cards.length - 1]?.querySelector('.chat-answer')?.textContent.trim() ?? '';
  })()`);
}

async function threadCount() {
  return evaluate("document.querySelectorAll('.chat-bubble.chat-assistant').length");
}

async function api(path) {
  return evaluate(
    `fetch(${JSON.stringify(path)}).then((r) => { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })`,
  );
}

async function newestTask() {
  const list = await api("/api/tasks?limit=1");
  return api(`/api/tasks/${list[0].task_id}`);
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
    }
  };

  ({ targetId } = await send("Target.createTarget", { url: "about:blank" }));
  ({ sessionId } = await send("Target.attachToTarget", { targetId, flatten: true }));
  await send("Page.enable");
  await send("Runtime.enable");
  await send("Emulation.setDeviceMetricsOverride", {
    width: 1440,
    height: 1000,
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

  const loaded = new Promise((resolve) => {
    const handler = (event) => {
      const message = JSON.parse(event.data);
      if (message.method === "Page.loadEventFired") {
        ws.removeEventListener("message", handler);
        resolve();
      }
    };
    ws.addEventListener("message", handler);
  });
  await send("Page.navigate", {
    url: `${BASE}${BASE.includes("?") ? "&" : "?"}workflows=${Date.now()}`,
  });
  await loaded;

  console.log(`Workflow testing ${BASE}`);
  await waitFor("document.querySelectorAll('[role=\"tab\"]').length === 4", "four tabs render");
  await waitFor("!!document.querySelector('.chat-composer textarea')", "request form renders");
  check((await threadCount()) === 0, "fresh browser session starts with an empty conversation");
  check(
    (await evaluate("document.querySelector('.chat-context input').value")) === "cust_001",
    "fresh session defaults to fixed customer cust_001",
  );
  await shot("01-fresh-session.png");

  // 1. Technical specialist.
  await clickText(".chip", "Technical issue");
  await sendAndWait("The mobile app crashes every time I open the sync screen. iPhone 15, app 4.2.", "Done");
  check((await lastReply()).includes("Troubleshooting steps"), "technical reply contains troubleshooting steps");
  await evaluate("document.querySelectorAll('.task-details')[0].open = true");
  await waitFor(
    "document.querySelectorAll('.task-details')[0].innerText.includes('Technical')",
    "details show the technical team handled it",
  );
  await clearToasts();
  await shot("02-technical-done.png");

  // 2. General question answered directly (no specialist).
  await sendAndWait("Remember that I prefer email updates.", "Done");
  check((await lastReply()).toLowerCase().includes("remember"), "general request gets a direct answer");
  await evaluate(`(() => {
    const cards = [...document.querySelectorAll('.task-details')];
    cards[cards.length - 1].open = true;
    return true;
  })()`);
  await waitFor(
    `(() => {
      const cards = [...document.querySelectorAll('.task-details')];
      return cards[cards.length - 1].innerText.includes('Direct answer');
    })()`,
    "details show a direct answer rather than a specialist",
  );

  // 3. Small refund inside the ₹100 rule.
  await clickText(".chip", "Small refund");
  await sendAndWait("Please refund ₹40 for invoice INV-1002 because I was overcharged.", "Done");
  check((await lastReply()).includes("₹40.00"), "small refund reply states the exact refunded amount");
  check((await lastReply()).includes("was sent"), "small refund confirms money was sent");
  await evaluate(`(() => {
    const cards = [...document.querySelectorAll('.task-details')];
    cards[cards.length - 1].open = true;
    return true;
  })()`);
  await waitFor(
    `(() => {
      const nodes = [...document.querySelectorAll('.history-label')];
      return nodes.some((n) => n.textContent.includes('Refund sent'));
    })()`,
    "plain-language history records the refund step",
  );
  await clearToasts();
  await shot("03-small-refund.png");

  // 4. Large refund pauses for a human.
  await clickText(".chip", "Large refund");
  await sendAndWait("Please refund ₹500 for invoice INV-1001 because I was double charged.", "Needs approval");
  check(
    await evaluate(`(() => {
      const cards = [...document.querySelectorAll('.chat-bubble.chat-assistant')];
      const text = cards[cards.length - 1].innerText;
      return text.includes('needs your approval') && text.includes('₹500.00');
    })()`),
    "request card explains the ₹500 approval and its amount",
  );
  await clearToasts();
  await shot("04-large-refund-waiting.png");

  // 5. Approve in the Approvals tab.
  await openTab("Approvals");
  await waitFor("!!document.querySelector('.approval')", "approvals tab lists the waiting refund");
  check(
    await evaluate(
      "[...document.querySelectorAll('.approval-facts dt')].some((n) => n.textContent.trim() === 'Approval needed over')",
    ),
    "approval card shows why a human is needed",
  );
  await shot("05-approvals.png");
  await clickText(".approval button", "Approve…");
  await waitFor("!!document.querySelector('.approval .btn-approve')", "approve asks for confirmation");
  const confirmLabel = await evaluate(
    "[...document.querySelectorAll('.approval button')].map((b) => b.textContent.trim()).find((t) => t.startsWith('Confirm'))",
  );
  check(confirmLabel === "Confirm ₹500.00 refund", `confirmation names the exact amount (${confirmLabel})`);
  await clickText(".approval button", confirmLabel);
  await waitFor(
    "[...document.querySelectorAll('.toast')].some((t) => t.textContent.toLowerCase().includes('decision saved'))",
    "approval is confirmed",
  );
  await waitFor("!document.querySelector('.approval')", "decided approval leaves the waiting list");
  await shot("06-approved.png");

  // 6. The customer-facing request now shows completion.
  await openTab("New request");
  await waitStatus("Done");
  check(
    (await lastReply()).toLowerCase().includes("approved refund"),
    "customer sees the approved refund completion",
  );

  // 7. Rejection path for a different customer.
  await clearToasts();
  await setCustomer("cust_003");
  await sendAndWait("Please refund ₹750 for invoice INV-3001 because I want the money back.", "Needs approval");
  await openTab("Approvals");
  await waitFor("!!document.querySelector('.approval')", "second refund waits for a decision");
  await clickText(".approval button", "Reject");
  await waitFor(
    "[...document.querySelectorAll('.toast')].some((t) => t.textContent.toLowerCase().includes('declined'))",
    "rejection confirms that no money was sent",
  );
  await clearToasts();
  await shot("07-rejected.png");
  await openTab("New request");
  await waitStatus("Declined");
  check((await lastReply()).includes("No refund was sent"), "customer sees that the refund was declined");

  // 8. Clarification and resume in the same task.
  await clearToasts();
  await setCustomer("cust_001");
  await sendAndWait("It doesn't work, please fix it.", "Needs more info");
  check(
    await evaluate(`(() => {
      const cards = [...document.querySelectorAll('.chat-bubble.chat-assistant')];
      return cards[cards.length - 1].innerText.includes('More detail needed');
    })()`),
    "unclear request asks for more detail",
  );
  await clearToasts();
  await shot("08-clarification.png");
  const beforeContinue = await threadCount();
  await setValue("input[aria-label='Your answer']", "The mobile app crashes when I open the sync screen. iPhone 15, app 4.2.", 0);
  await clickText("button", "Continue");
  await waitStatus("Done");
  check((await lastReply()).includes("Troubleshooting steps"), "clarified request completes in the same card");
  check(
    (await threadCount()) === beforeContinue,
    `conversation stays one card per request (${await threadCount()})`,
  );
  await clearToasts();

  // 9. Out-of-scope and over-refund guardrails.
  await sendAndWait("What's the weather in Mumbai tomorrow?", "Not supported");
  check((await lastReply()).includes("outside this assistant's scope"), "off-topic request is refused politely");
  await sendAndWait("Please refund ₹5000 for invoice INV-1001.", "Failed");
  check((await lastReply()).includes("could not be prepared"), "impossible refund fails safely with a reason");
  check(!(await lastReply()).includes("5000.00 for invoice INV-1001 was sent"), "impossible refund never claims money was sent");

  // 10. New conversation clears the screen but requests stay saved.
  const firstTaskId = await evaluate(
    "document.querySelector('.chat-bubble.chat-assistant .task-id')?.textContent.trim() ?? ''",
  );
  await clickText(".head-actions button", "New conversation");
  await waitFor("!!document.querySelector('.confirm-clear')", "new conversation asks before clearing");
  await clickText(".confirm-clear button", "Clear and start");
  await waitFor("!!document.querySelector('.chat-empty')", "new conversation clears the conversation");
  await clearToasts();
  check((await threadCount()) === 0, "no old request remains on screen");
  check(
    (await evaluate("document.querySelector('.chat-context input').value")) === "cust_001",
    "new conversation resets customer context",
  );
  await openTab("Activity");
  await waitFor("!document.querySelector('.activity-item')", "activity is empty at the start of a new conversation");
  await openTab("New request");

  // Saved on the server: a later request can still read the old task.
  const saved = await evaluate(
    `fetch('/api/tasks/${firstTaskId}').then((r) => r.json()).then((t) => t.status)`,
  );
  check(saved === "completed", `earlier task remains saved on the server (${saved})`);

  // 11. A second session works with a different fixed customer.
  await setCustomer("cust_002");
  await sendAndWait("Please refund ₹40 for invoice INV-2002 because I was overcharged.", "Done");
  check((await lastReply()).includes("₹40.00"), "new conversation handles a different customer's refund");
  check((await threadCount()) === 1, "new conversation has exactly one request");
  await clearToasts();
  await shot("09-new-session.png");

  // 12. Browser reload is a new session; server data is still readable.
  const loadedAgain = new Promise((resolve) => {
    const handler = (event) => {
      const message = JSON.parse(event.data);
      if (message.method === "Page.loadEventFired") {
        ws.removeEventListener("message", handler);
        resolve();
      }
    };
    ws.addEventListener("message", handler);
  });
  await send("Page.reload", { ignoreCache: true });
  await loadedAgain;
  await waitFor("!!document.querySelector('.chat-composer textarea')", "page reload renders");
  check((await threadCount()) === 0, "reload starts a fresh conversation by design");
  const persisted = await evaluate(
    `fetch('/api/tasks/${firstTaskId}').then((r) => r.json()).then((t) => t.status)`,
  );
  check(persisted === "completed", `activity data survives the reload on the server (${persisted})`);

  // 13. Guide and phone layout.
  await openTab("Guide");
  await waitFor("document.body.innerText.includes('How it works, step by step')", "guide renders");
  await clearToasts();
  await shot("10-guide.png");
  await openTab("New request");
  await send("Emulation.setDeviceMetricsOverride", {
    width: 390,
    height: 844,
    deviceScaleFactor: 2,
    mobile: true,
  });
  await pause(500);
  const overflow = await evaluate(
    "({ doc: document.documentElement.scrollWidth, inner: window.innerWidth })",
  );
  check(overflow.doc <= overflow.inner, `no horizontal overflow at 390px (${overflow.doc})`);
  await shot("11-mobile-request.png");

  // 14. The seven-step customer story, traced stage by stage on cust_004.
  // This customer is untouched by the earlier flows, so balances stay stable.
  await send("Emulation.setDeviceMetricsOverride", {
    width: 1440,
    height: 1040,
    deviceScaleFactor: 1,
    mobile: false,
  });
  await setCustomer("cust_004");
  await sendAndWait(
    "My order was delayed. Can I get a ₹500 refund for invoice INV-4001?",
    "Needs approval",
  );
  const pendingStory = await newestTask();
  check(pendingStory.route === "billing_worker", "1-2. supervisor routes the refund to billing");
  check(pendingStory.worker === "billing", "3. the billing specialist handles it");
  check(
    pendingStory.approval?.status === "pending" && pendingStory.approval.amount_inr === 500,
    "5. the ₹500 refund waits for a person",
  );
  const storyTools = pendingStory.execution_log
    .filter((entry) => entry.event === "tool_call")
    .map((entry) => entry.data?.tool);
  check(
    storyTools.includes("lookup_customer") && storyTools.includes("prepare_refund"),
    `4. customer and policy were checked (${storyTools.join(", ")})`,
  );
  await clearToasts();
  await shot("12-story-waiting.png");
  await evaluate(`(() => {
    const cards = [...document.querySelectorAll('.task-details')];
    cards[cards.length - 1].open = true;
  })()`);
  await waitFor(
    `(() => {
      const cards = [...document.querySelectorAll('.task-details')];
      return cards[cards.length - 1]?.innerText.includes("Found the customer's account");
    })()`,
    "4. the check is visible in plain language",
  );
  await shot("13-story-details.png");

  await openTab("Approvals");
  await waitFor("!!document.querySelector('.approval')", "5. the approval queue shows the request");
  await clickText(".approval button", "Approve…");
  await waitFor("!!document.querySelector('.approval .btn-approve')", "6. approval asks for confirmation");
  await clickText(".approval button", "Confirm ₹500.00 refund");
  let story = await api(`/api/tasks/${pendingStory.task_id}`);
  for (let attempt = 0; attempt < 75 && story.status !== "completed"; attempt += 1) {
    await pause(200);
    story = await api(`/api/tasks/${pendingStory.task_id}`);
  }
  check(story.status === "completed", `6. the approved task completes (${story.status})`);
  check(
    /Confirmation number rfd_/.test(story.final_response),
    "6. the refund executed once with a confirmation number",
  );
  await openTab("New request");
  await waitFor(
    "document.body.innerText.includes('Confirmation number rfd_')",
    "7. the customer sees the final reply",
  );
  await clearToasts();
  await shot("14-story-done.png");

  // Step 7: the record survives a reload and is reachable from Activity.
  const storyReload = new Promise((resolve) => {
    const handler = (event) => {
      if (JSON.parse(event.data).method === "Page.loadEventFired") {
        ws.removeEventListener("message", handler);
        resolve();
      }
    };
    ws.addEventListener("message", handler);
  });
  await send("Page.reload", { ignoreCache: true });
  await storyReload;
  await waitFor("!!document.querySelector('.chat-composer textarea')", "7. reload renders the console");
  await openTab("Activity");
  await pause(400);
  await evaluate("document.querySelector('.toolbar-toggle')?.click()");
  await waitFor("document.querySelectorAll('.activity-item').length > 0", "7. Activity finds the saved request");
  await evaluate(`(() => {
    const row = [...document.querySelectorAll('.activity-item')]
      .find((item) => item.textContent.includes('INV-4001'));
    if (row) row.click();
  })()`);
  await waitFor(
    "document.body.innerText.includes('Confirmation number rfd_')",
    "7. reopening the saved request restores the reply",
  );
  await clearToasts();
  await shot("15-story-saved.png");

  // 15. The prompt's exact delayed-order example: clarify, answer, approve.
  await clickText(".head-actions button", "New conversation");
  await waitFor("!!document.querySelector('.confirm-clear')", "new story conversation asks first");
  await clickText(".confirm-clear button", "Clear and start");
  await waitFor("!!document.querySelector('.chat-empty')", "story conversation clears");
  await setCustomer("cust_004");
  await sendAndWait("My order was delayed. Can I get a refund?", "Needs more info");
  check(
    (await evaluate("document.querySelectorAll('.chat-user').length")) === 1,
    "the first customer message is one turn",
  );
  await clearToasts();
  await shot("16-story-clarify.png");
  await setValue("input[aria-label='Your answer']", "₹400 for invoice INV-4001", 0);
  await clickText("button", "Continue");
  await waitStatus("Needs approval");
  check(
    (await evaluate("document.querySelectorAll('.chat-user').length")) === 2,
    "the answer appears as its own customer turn",
  );
  check(
    (await evaluate("document.querySelectorAll('.chat-turn').length")) === 1,
    "the clarification question stays visible as its own assistant turn",
  );
  await clickText(".task .btn-approve", "Approve…");
  await waitFor("!!document.querySelector('.task .btn-approve')", "the follow-up asks for confirmation");
  await clickText(".task .btn-approve", "Confirm ₹400.00 refund");
  await waitStatus("Done");
  check((await lastReply()).includes("Confirmation number rfd_"), "the clarified request completes");
  const resumedStory = await newestTask();
  check(
    resumedStory.request.includes("My order was delayed") &&
      resumedStory.request.includes("₹400 for invoice INV-4001"),
    "the saved request keeps both the original ask and the answer",
  );
  await clearToasts();
  await shot("17-story-clarified.png");

  // 16. A restarted demo: storage forgets the story, the saved copy brings it
  // back. The script cannot stop the server CI owns, so it reproduces the
  // effect the hosted demo shows after a restart — this customer's rows are
  // gone — then uses the same save/restore controls a person would.
  const snapshot = await api("/api/admin/export");
  const refundsBefore = snapshot.refunds.length;
  check(snapshot.tasks.length >= 2, `save a copy of ${snapshot.tasks.length} requests`);
  const purged = await evaluate(`fetch('/api/admin/users/cust_004/data', {
    method: 'DELETE',
  }).then((r) => { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })`);
  const purgedCount = Object.values(purged.deleted ?? {}).reduce(
    (total, value) => total + (Number(value) || 0),
    0,
  );
  check(purgedCount >= 1, `the demo forgets cust_004 (${purgedCount} records)`);

  const afterForget = new Promise((resolve) => {
    const handler = (event) => {
      if (JSON.parse(event.data).method === "Page.loadEventFired") {
        ws.removeEventListener("message", handler);
        resolve();
      }
    };
    ws.addEventListener("message", handler);
  });
  await send("Page.reload", { ignoreCache: true });
  await afterForget;
  await waitFor("!!document.querySelector('.chat-composer textarea')", "the reloaded console renders");
  await openTab("Activity");
  await evaluate("document.querySelector('.toolbar-toggle')?.click()");
  await waitFor("document.querySelectorAll('.activity-item').length > 0", "Activity loads");
  const gone = await evaluate(
    "[...document.querySelectorAll('.activity-item')].some((item) => item.textContent.includes('INV-4001'))",
  );
  check(!gone, "the forgotten request is gone from Activity");
  await shot("18-story-forgotten.png");

  await clickText(".activity-backup button", "Restore a copy");
  await evaluate(`(() => {
    const input = document.querySelector('.activity-backup input[type=file]');
    const data = new DataTransfer();
    data.items.add(new File([${JSON.stringify(JSON.stringify(snapshot))}], 'story-copy.json', {
      type: 'application/json',
    }));
    input.files = data.files;
    input.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
  })()`);
  await waitFor("!!document.querySelector('.activity-restore')", "the chosen copy is summarised");
  await shot("19-story-restore-preview.png");
  await clickText(".activity-restore button", "Restore these records");
  await waitFor(
    "document.querySelector('.activity-backup [role=status]')?.textContent?.match(/Restored|already saved/)",
    "the copy is restored",
  );
  await pause(600);
  await waitFor(
    "[...document.querySelectorAll('.activity-item')].some((item) => item.textContent.includes('INV-4001'))",
    "the forgotten request is listed again",
  );
  await pause(300);
  await evaluate(`(() => {
    const row = [...document.querySelectorAll('.activity-item')]
      .find((item) => item.textContent.includes('INV-4001'));
    row.click();
  })()`);
  await waitFor(
    `(() => {
      const question = [...document.querySelectorAll('.chat-bubble.chat-user')]
        .some((node) => node.textContent.includes('INV-4001'));
      return question && document.body.innerText.includes('Confirmation number rfd_');
    })()`,
    "the restored request keeps its question and answer",
  );
  const restoredStoryView = await api(`/api/tasks/${pendingStory.task_id}`);
  const restoredRoles = restoredStoryView.conversation.map((turn) => turn.role).join(",");
  check(
    restoredRoles === "user,assistant",
    `the saved copy holds both messages in order (${restoredRoles || "none"})`,
  );
  check(
    restoredStoryView.conversation[0]?.content.includes("INV-4001"),
    "the restored question is the original ask",
  );
  const bubbles = await evaluate(`(() => {
    const asks = [...document.querySelectorAll('.chat-bubble.chat-user')]
      .filter((node) => node.textContent.includes('INV-4001'));
    const answers = [...document.querySelectorAll('.chat-bubble.chat-assistant')]
      .filter((node) => node.textContent.includes('Confirmation number rfd_'));
    return { asks: asks.length, answers: answers.length };
  })()`);
  check(
    bubbles.asks === 1 && bubbles.answers === 1,
    `the screen shows one question and one answer (${bubbles.asks}/${bubbles.answers})`,
  );
  const restoredRefunds = (await api("/api/admin/export")).refunds.length;
  check(
    restoredRefunds === refundsBefore,
    `restoring did not refund twice (${restoredRefunds} refund${restoredRefunds === 1 ? "" : "s"})`,
  );
  await clearToasts();
  await shot("20-story-restored.png");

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
  await new Promise((resolve) => setTimeout(resolve, 500));
  try {
    fs.rmSync(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
  } catch {
    /* a leftover temp profile is harmless */
  }
}

if (failures.length > 0) {
  console.error(`\nWorkflow test failed (${failures.length}):`);
  for (const failure of failures) console.error(` - ${failure}`);
  process.exit(1);
}
console.log("\nWorkflow test passed.");
