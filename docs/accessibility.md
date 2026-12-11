# Accessibility verification

The console is checked automatically, but an automated audit cannot hear what a
screen reader actually says. This file records what is covered by machine and
provides the short manual pass that is still required before calling the
interface accessible.

## What is automated

`npm run a11y --prefix frontend` runs against the built console and checks:

- axe-core WCAG 2.0, 2.1 and 2.2 A/AA rules on all four sections in light and
  dark themes;
- keyboard navigation across the tab bar (Arrow keys), the details disclosure
  (Enter) and the filter listbox (Enter/Escape);
- Chrome's accessibility tree: every tab is a named `tab`, every heading is
  exposed, and no button, link, tab, textbox or combobox is unnamed;
- heading order starts at h1 and never skips a level.

The browser smoke test and the accessibility audit both run in CI, so a
structural regression fails the build. A virtual screen reader (Guidepup) was
also used during development to walk all four sections; that is a spoken-order
proxy, not a human listening test.

## Manual pass: VoiceOver (macOS)

1. Open <https://support-ops-assistant.vercel.app> in Chrome or Safari.
2. Press `Cmd+F5` to start VoiceOver, then use `Control+Option+Right/Left` to
   move and `Control+Option+Space` to activate.
3. On the **Guide** section, confirm VoiceOver reads:
   - the page heading first, then the five summary counts;
   - the workflow steps in order, without repeating a step number;
   - the limits table as a table (row/column counts announced).
4. Open **New request**:
   - Tab to the customer and case fields; each must announce its label, not
     "edit text".
   - Send a request and confirm the reply region is announced once, and that
     the per-reply **Details** control says "collapsed" / "expanded".
   - Open a request that was restored from a saved copy: the Customer message
     and the Assistant answer must both be present and announced in that order.
   - Open **Details** and confirm the "What happened" list is read in order,
     with no raw node or tool names.
5. Open **Approvals**:
   - The count badge must be part of the tab name ("Approvals, 1 pending") and
     must not be read twice.
   - Tab to **Approve**; the name must include the action, and the confirmation
     dialog must announce the refund amount and default focus on Cancel.
   - **Reject** stays single-step and must announce its result through the
     polite status region.
6. Open **Activity**:
   - Each row must announce its status and time; the filter must announce the
     selected value and whether the list expanded.
   - When a refund is close to its decision deadline, the warning at the top of
     the list must be announced as a status, with the Refund count and the
     **Open Approvals** action reachable in reading order. Approvals carries the
     same warning above its list, naming the soonest deadline.
   - With no saved records, the empty list must offer **Restore a copy** and
     open the same picker as the button at the bottom of the page.
   - At the bottom, **Save a copy** and **Restore a copy** must each announce
     their purpose, and Tab must not stop on the hidden file picker (the visible
     **Restore a copy** button opens it).
   - After choosing a saved file, the confirmation must announce how many
     requests and decisions it contains before anything is written.
7. Switch theme (light/dark) and repeat steps 3–6 once; contrast is audited,
   but focus visibility and announcements can differ.
8. Resize to a phone width (or use responsive mode at 390 px). The icon-only
   navigation must still announce the full tab name, and no control may become
   unreachable by keyboard.

## Manual pass: NVDA (Windows)

Run NVDA with Firefox or Chrome and repeat the checks above. In addition:

- Use `Insert+F7` to list landmarks/headings and confirm one h1 per section and
  a sensible outline.
- Use browse mode (`H`, `T`, `B`) to confirm the tables and buttons appear in
  reading order.
- In forms mode, confirm the send button reports busy/disabled state while a
  request is in flight.

## Recording a result

Note the browser, screen reader and version, the section, what was announced,
and whether it matched the expected text above. If something is wrong, file it
with the spoken phrase and the visible label so the accessible name can be
fixed at the source rather than patched with an `aria-label`.

## Current coverage notes

- Every primary button uses the `--on-brand` token: white on the light accent in
  the light theme, dark ink on the same accent in the dark theme. White on the
  dark theme's `#7d90ff` was 2.87:1, which also failed when the Send button was
  disabled (opacity blends the accent towards the surface). Both themes are now
  scanned in the enabled and disabled state.
- The audit seeds a completed request and a pending approval. The sample invoice
  balances are finite, so a reused database may return a safe failure instead of
  a completion. That is a valid populated state: the audit notes it and still
  scans the card, rather than failing on data that is already spent.

## Known limits

- Animations respect `prefers-reduced-motion`; panel fades, toasts, the select
  menu and the pipeline pulse are also switched off under `forced-colors:
  active`, so high-contrast mode never shows a half-painted transition.
- The console has no authentication; the screen-reader pass does not cover
  sign-in or key management because those screens do not exist.
- A virtual screen reader and automated checks cannot detect confusing but
  technically valid announcements. Only the manual passes above can.
