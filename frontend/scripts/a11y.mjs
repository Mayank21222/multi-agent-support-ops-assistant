#!/usr/bin/env node
// Accessibility audit for the built console.
//
// Injects axe-core into the page over the DevTools Protocol, scans all four
// tabs in light and dark themes, and checks the core keyboard paths manually.
// This is an automated proxy for a screen-reader pass, not a substitute for one.
//
//   SMOKE_BASE=http://127.0.0.1:4173 node frontend/scripts/a11y.mjs

import { spawn } from "node:child_process";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import axe from "axe-core";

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

const profile = fs.mkdtempSync(path.join(os.tmpdir(), "support-ops-a11y-"));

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
  { stdio: "ignore" },
);

let ws;
let sessionId;
let targetId;
let nextId = 1;
const pending = new Map();
const events = new Map();
const failures = [];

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

/**
 * A real Enter press. `code` alone does not fire a button's default action in
 * headless Chrome; the virtual key code plus a text payload does.
 */
async function pressEnter() {
  await send("Input.dispatchKeyEvent", {
    type: "keyDown",
    key: "Enter",
    code: "Enter",
    text: "\r",
    unmodifiedText: "\r",
    windowsVirtualKeyCode: 13,
    nativeVirtualKeyCode: 13,
  });
  await send("Input.dispatchKeyEvent", {
    type: "keyUp",
    key: "Enter",
    code: "Enter",
    windowsVirtualKeyCode: 13,
    nativeVirtualKeyCode: 13,
  });
}

async function waitFor(expression, label, timeout = 30000) {
  const start = Date.now();
  while (Date.now() - start < timeout) {
    if (await evaluate(expression)) return;
    await new Promise((resolve) => setTimeout(resolve, 150));
  }
  failures.push(`timeout: ${label}`);
}

/** Wait for one of several states; returns the index that matched, or -1. */
async function waitForAny(expressions, label, timeout = 45000) {
  const start = Date.now();
  while (Date.now() - start < timeout) {
    for (let index = 0; index < expressions.length; index += 1) {
      if (await evaluate(expressions[index])) return index;
    }
    await new Promise((resolve) => setTimeout(resolve, 150));
  }
  failures.push(`timeout: ${label}`);
  return -1;
}

/** The outcome pill of the newest reply only, never an older exchange. */
function newestReplyIs(states) {
  return `(() => {
    const cards = [...document.querySelectorAll('.chat-assistant')];
    const card = cards[cards.length - 1];
    const label = card?.querySelector('.pill')?.textContent.trim() ?? '';
    return ${JSON.stringify(states)}.includes(label);
  })()`;
}

async function connect() {
  for (let i = 0; i < 200; i += 1) {
    try {
      const response = await fetch(`http://127.0.0.1:${cdpPort}/json/version`);
      if (response.ok) {
        const version = await response.json();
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
            message.error
              ? reject(new Error(JSON.stringify(message.error)))
              : resolve(message.result);
            return;
          }
          const waiters = events.get(message.method);
          if (waiters) {
            events.delete(message.method);
            for (const resolve of waiters) resolve(message.params);
          }
        };
        return;
      }
    } catch {
      /* not listening yet */
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error("Chrome did not expose DevTools");
}

const structure = { unnamed: [], headingIssues: [], states: 0 };

async function checkTree(name) {
  const { nodes } = await send("Accessibility.getFullAXTree");
  structure.states += 1;
  const interactive = new Set(["button", "link", "tab", "textbox", "combobox", "checkbox"]);
  for (const node of nodes) {
    if (node.ignored) continue;
    if (interactive.has(node.role?.value) && !(node.name?.value ?? "").trim()) {
      structure.unnamed.push(`${name}: ${node.role.value}`);
    }
  }
  // Use DOM order for heading sequence: screen readers follow document order,
  // while the flat AX node array is not guaranteed to be in reading order.
  const headings = await evaluate(`
    [...document.querySelectorAll('h1,h2,h3,h4,h5,h6')]
      .filter((heading) => heading.offsetParent !== null)
      .map((heading) => ({
        name: heading.textContent.trim(),
        level: Number(heading.tagName.slice(1)),
      }))
  `);
  if (headings.length === 0) {
    structure.headingIssues.push(`${name}: no headings exposed`);
    return;
  }
  if (headings[0].level !== 1) {
    structure.headingIssues.push(`${name}: first heading is level ${headings[0].level}`);
  }
  for (let index = 1; index < headings.length; index += 1) {
    if (headings[index].level > headings[index - 1].level + 1) {
      structure.headingIssues.push(
        `${name}: "${headings[index].name}" jumps from h${headings[index - 1].level} to h${headings[index].level}`,
      );
    }
    if (!headings[index].name) structure.headingIssues.push(`${name}: empty heading`);
  }
}

async function scan(name) {
  const result = await evaluate(`axe.run(document, {
    runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
  }).then((r) => r.violations.map((v) => ({
    id: v.id,
    impact: v.impact,
    help: v.help,
    nodes: v.nodes.slice(0, 4).map((n) => n.target.join(" ")),
    summary: v.nodes[0]?.failureSummary ?? "",
  })))`);

  if (result.length === 0) {
    console.log(`  ok  ${name}: no WCAG A/AA violations`);
    return;
  }
  for (const violation of result) {
    failures.push(`${name}: ${violation.id} (${violation.impact}) — ${violation.help}`);
    console.error(`  FAIL ${name}: ${violation.id} (${violation.impact})`);
    console.error(`       ${violation.help}`);
    for (const target of violation.nodes) console.error(`       at ${target}`);
    if (violation.summary) {
      console.error(`       ${violation.summary.split("\n").slice(0, 2).join(" ")}`);
    }
  }
}

async function setTheme(theme) {
  await evaluate(`document.querySelector('.theme-toggle')?.click()`);
  await new Promise((resolve) => setTimeout(resolve, 300));
  const current = await evaluate("document.documentElement.dataset.theme");
  if (current !== theme) throw new Error(`could not switch to ${theme} theme`);
}

async function openTab(name) {
  await evaluate(
    `[...document.querySelectorAll('[role="tab"]')].find((tab) => tab.textContent.includes(${JSON.stringify(name)})).click()`,
  );
  await new Promise((resolve) => setTimeout(resolve, 450));
}

async function typeMessage(text) {
  await evaluate(`(() => {
    const area = document.querySelector('.chat-composer textarea');
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
    setter.call(area, ${JSON.stringify(text)});
    area.dispatchEvent(new Event('input', { bubbles: true }));
    return true;
  })()`);
  await evaluate(`(() => {
    [...document.querySelectorAll('.chat-composer button')]
      .find((button) => button.textContent.trim() === 'Send').click();
    return true;
  })()`);
}

async function run() {
  await connect();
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

  const loaded = once("Page.loadEventFired");
  await send("Page.navigate", { url: `${BASE}${BASE.includes("?") ? "&" : "?"}a11y=${Date.now()}` });
  await loaded;
  await waitFor("!!document.querySelector('.chat-composer textarea')", "console loads");
  await send("Accessibility.enable");
  await evaluate(axe.source);

  // Seed one completed request and one pending approval so the scans cover
  // populated cards, not only empty states. The fixed sample data has finite
  // balances, so a reused demo database may already have spent them; a safe
  // failure is a valid populated state and must not abort the audit.
  await typeMessage("Please refund ₹40 for invoice INV-1002 because I was overcharged.");
  await waitFor(
    "document.querySelectorAll('.chat-assistant').length >= 1",
    "first reply appears",
    60000,
  );
  const firstOutcome = await waitForAny(
    [
      newestReplyIs(["Done"]),
      newestReplyIs(["Failed", "Not supported", "Declined"]),
    ],
    "first sample request settles",
  );
  if (firstOutcome === 1) {
    console.log("  note  sample refund already used; scanning the safe-failure state instead");
  }

  await typeMessage("Please refund ₹500 for invoice INV-1001 because I was double charged.");
  await waitFor(
    "document.querySelectorAll('.chat-assistant').length >= 2",
    "second reply appears",
    60000,
  );
  const secondOutcome = await waitForAny(
    [
      newestReplyIs(["Needs approval"]),
      newestReplyIs(["Done", "Failed", "Not supported", "Declined"]),
    ],
    "second sample request settles",
  );
  if (secondOutcome === 1) {
    console.log("  note  no pending approval was created; scanning the settled state instead");
  }
  await evaluate("document.querySelectorAll('.task-details').forEach((node) => { node.open = true; })");

  const TABS = [
    ["New request", "request"],
    ["Approvals", "approvals"],
    ["Activity", "activity"],
    ["Guide", "guide"],
  ];

  console.log("Accessibility scan (light theme)");
  for (const [label, name] of TABS) {
    await openTab(label);
    await scan(name);
    await checkTree(name);
  }

  console.log("Accessibility scan (dark theme)");
  await setTheme("dark");
  for (const [label, name] of TABS) {
    await openTab(label);
    await scan(`${name} (dark)`);
    await checkTree(`${name} (dark)`);
  }

  // Keyboard paths a mouse-only test would miss.
  console.log("Keyboard checks");
  await openTab("Guide");
  await evaluate("document.getElementById('nav-guide').focus()");
  await send("Input.dispatchKeyEvent", { type: "keyDown", key: "ArrowDown", code: "ArrowDown" });
  await send("Input.dispatchKeyEvent", { type: "keyUp", key: "ArrowDown", code: "ArrowDown" });
  await new Promise((resolve) => setTimeout(resolve, 300));
  const afterArrow = await evaluate(
    "({ tab: document.activeElement?.id, selected: document.querySelector('[role=tab][aria-selected=true]')?.id })",
  );
  if (afterArrow.tab === "nav-request" && afterArrow.selected === "nav-request") {
    console.log("  ok  arrow keys move between tabs and move focus");
  } else {
    failures.push(`arrow keys: ${JSON.stringify(afterArrow)}`);
    console.error(`  FAIL arrow keys: ${JSON.stringify(afterArrow)}`);
  }

  await evaluate(`(() => {
    const summary = document.querySelector('.task-details > summary');
    summary.focus();
    return true;
  })()`);
  await send("Input.dispatchKeyEvent", { type: "keyDown", key: "Enter", code: "Enter" });
  await send("Input.dispatchKeyEvent", { type: "keyUp", key: "Enter", code: "Enter" });
  await new Promise((resolve) => setTimeout(resolve, 200));
  const detailsOpen = await evaluate("document.querySelector('.task-details')?.open === true");
  if (detailsOpen) console.log("  ok  Enter toggles the details disclosure");
  else {
    failures.push("details disclosure did not open with Enter");
    console.error("  FAIL details disclosure did not open with Enter");
  }

  await openTab("Activity");
  await waitFor("!!document.querySelector('.select-trigger')", "activity filter renders");
  await new Promise((resolve) => setTimeout(resolve, 300));
  let selectOpen = false;
  // A slow data refresh can steal the first keypress; retry the open once.
  for (let attempt = 0; attempt < 2 && !selectOpen; attempt += 1) {
    await evaluate("document.querySelector('.select-trigger')?.focus()");
    await send("Input.dispatchKeyEvent", { type: "keyDown", key: "Enter", code: "Enter" });
    await send("Input.dispatchKeyEvent", { type: "keyUp", key: "Enter", code: "Enter" });
    await new Promise((resolve) => setTimeout(resolve, 250));
    selectOpen = await evaluate("!!document.querySelector('.select-menu')");
  }
  await send("Input.dispatchKeyEvent", { type: "keyDown", key: "Escape", code: "Escape" });
  await send("Input.dispatchKeyEvent", { type: "keyUp", key: "Escape", code: "Escape" });
  await new Promise((resolve) => setTimeout(resolve, 150));
  const selectClosed = await evaluate("!document.querySelector('.select-menu')");
  if (selectOpen && selectClosed) {
    console.log("  ok  filter menu opens with Enter and closes with Escape");
  } else {
    failures.push("filter menu keyboard path failed");
    console.error("  FAIL filter menu keyboard path failed");
  }

  // The save/restore row is new, so check it by name and by keyboard
  // reachability instead of assuming the generic control scan covers it.
  const backup = await evaluate(`(() => {
    const row = document.querySelector('.activity-backup');
    if (!row) return null;
    const buttons = [...row.querySelectorAll('button')].map((button) => ({
      name: (button.textContent || '').trim(),
      focusable: button.tabIndex >= 0 && !button.disabled,
    }));
    const picker = row.querySelector('input[type=file]');
    return {
      buttons,
      pickerLabel: picker ? (picker.getAttribute('aria-label') || '').trim() : '',
      pickerTabStop: picker ? picker.tabIndex >= 0 : true,
    };
  })()`);
  if (
    backup &&
    backup.buttons.length === 2 &&
    backup.buttons.every((button) => button.name && button.focusable) &&
    backup.pickerLabel &&
    !backup.pickerTabStop
  ) {
    console.log("  ok  save and restore controls are named and keyboard reachable");
  } else {
    failures.push(`save/restore controls: ${JSON.stringify(backup)}`);
    console.error(`  FAIL save/restore controls: ${JSON.stringify(backup)}`);
  }

  // Keyboard walkthrough of restore: reach the button, activate it, load a
  // file, then confirm with Tab + Enter. A page cannot script the native file
  // chooser, so the file is attached programmatically after the button is
  // pressed; every navigation and confirmation step is keyboard-only.
  const snapshotText = await evaluate(
    "fetch('/api/admin/export').then((response) => response.text())",
  );
  let snapshot = null;
  try {
    snapshot = JSON.parse(snapshotText);
  } catch {
    snapshot = null;
  }
  // A hosted demo can answer the export from a different empty instance than
  // the one that rendered the page, so there may be nothing to restore. The
  // walkthrough only means something when the export actually holds records.
  const restorable = Boolean(
    snapshot &&
      ((snapshot.tasks?.length ?? 0) +
        (snapshot.approvals?.length ?? 0) +
        (snapshot.refunds?.length ?? 0) >
        0),
  );
  let keyboardRestore = false;
  let keyboardRestoreSkipped = false;
  if (!snapshot) {
    failures.push("could not read the export for the keyboard restore check");
    console.error("  FAIL could not read the export for the keyboard restore check");
  } else if (!restorable) {
    keyboardRestore = true;
    keyboardRestoreSkipped = true;
    console.log("  note  no saved records to restore here; the restore walkthrough is skipped");
  } else {
    await evaluate(`(() => {
      const button = [...document.querySelectorAll('.activity-backup .inline-form button')]
        .find((item) => item.textContent.trim() === 'Restore a copy');
      button?.focus();
      return true;
    })()`);
    await pressEnter();
    await new Promise((resolve) => setTimeout(resolve, 150));
    await evaluate(`(() => {
      const input = document.querySelector('.activity-backup input[type=file]');
      const data = new DataTransfer();
      data.items.add(new File([${JSON.stringify(snapshotText)}], 'keyboard-copy.json', {
        type: 'application/json',
      }));
      input.files = data.files;
      input.dispatchEvent(new Event('change', { bubbles: true }));
      return true;
    })()`);
    await waitFor("!!document.querySelector('.activity-restore')", "restore preview appears");
    // The hidden picker is not a Tab stop, so one Tab reaches the confirmation.
    await send("Input.dispatchKeyEvent", { type: "keyDown", key: "Tab", code: "Tab" });
    await send("Input.dispatchKeyEvent", { type: "keyUp", key: "Tab", code: "Tab" });
    await new Promise((resolve) => setTimeout(resolve, 150));
    const confirmFocused = await evaluate(
      "document.activeElement?.textContent?.includes('Restore these records') === true",
    );
    await pressEnter();
    await waitFor(
      "document.querySelector('.activity-backup [role=status]')?.textContent?.match(/Restored|already saved/)",
      "restore finishes from the keyboard",
      15000,
    );
    keyboardRestore = confirmFocused;
  }
  if (keyboardRestore && !keyboardRestoreSkipped) {
    console.log("  ok  Tab and Enter reach the restore confirmation and finish it");
  } else if (!keyboardRestoreSkipped) {
    failures.push("keyboard restore path failed");
    console.error("  FAIL keyboard restore path failed");
  }

  const labels = await evaluate(
    "[...document.querySelectorAll('[role=tab]')].map((tab) => (tab.getAttribute('aria-label') || tab.textContent).trim())",
  );
  if (labels.every(Boolean)) console.log("  ok  every navigation tab has an accessible name");
  else {
    failures.push(`missing tab names: ${JSON.stringify(labels)}`);
    console.error(`  FAIL missing tab names: ${JSON.stringify(labels)}`);
  }

  // Accessibility-tree review across every tab/theme state.
  if (structure.unnamed.length === 0) {
    console.log(
      `  ok  ${structure.states} tab states have no unnamed interactive controls`,
    );
  } else {
    failures.push(`unnamed controls: ${structure.unnamed.join(", ")}`);
    console.error(`  FAIL unnamed controls: ${structure.unnamed.join(", ")}`);
  }
  if (structure.headingIssues.length === 0) {
    console.log("  ok  heading order and names are valid in the accessibility tree");
  } else {
    failures.push(`heading structure: ${structure.headingIssues.join("; ")}`);
    console.error(`  FAIL heading structure: ${structure.headingIssues.join("; ")}`);
  }
}

try {
  await run();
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
  await new Promise((resolve) => setTimeout(resolve, 400));
  try {
    fs.rmSync(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
  } catch {
    /* harmless temp profile */
  }
}

if (failures.length > 0) {
  console.error(`\nAccessibility audit failed (${failures.length}):`);
  for (const failure of failures) console.error(` - ${failure}`);
  process.exit(1);
}
console.log("\nAccessibility audit passed.");
