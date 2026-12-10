import { useCallback, useEffect, useId, useRef, useState } from "react";
import type { KeyboardEvent as ReactKeyboardEvent, ReactNode } from "react";
import { useToast } from "../hooks/useToast";
import { IconCheck, IconChevronDown } from "../icons";

export function Card({ title, subtitle, actions, children }: {
  title?: string;
  subtitle?: string;
  actions?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section className="card">
      {(title || actions) && (
        <header className="card-head">
          <div>
            {title && <h2>{title}</h2>}
            {subtitle && <p className="muted">{subtitle}</p>}
          </div>
          {actions && <div className="card-actions">{actions}</div>}
        </header>
      )}
      {children}
    </section>
  );
}

export function ErrorBanner({ message }: { message: string | null }) {
  if (!message) return null;
  return (
    <div className="banner banner-error" role="alert">
      {message}
    </div>
  );
}

export function Notice({ tone = "info", children }: { tone?: "info" | "success" | "warn"; children: ReactNode }) {
  return (
    <div className={`banner banner-${tone}`} role={tone === "success" ? "status" : undefined}>
      {children}
    </div>
  );
}

export function Empty({ children, action }: { children: ReactNode; action?: ReactNode }) {
  return (
    <div className="empty">
      <p>{children}</p>
      {action}
    </div>
  );
}

const STATUS_LABELS: Record<string, string> = {
  completed: "Done",
  running: "In progress",
  pending: "Waiting",
  approved: "Approved",
  rejected: "Declined",
  waiting_for_approval: "Needs approval",
  waiting_for_clarification: "Needs more info",
  out_of_scope: "Not supported",
  max_steps_exceeded: "Stopped",
  failed: "Failed",
};

/** Plain-language label for any internal status value. */
export function statusLabel(status: string): string {
  const known = STATUS_LABELS[status];
  if (known) return known;
  const words = status.replace(/_/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function StatusPill({ status }: { status: string }) {
  return <span className={`pill pill-${status.replace(/_/g, "-")}`}>{statusLabel(status)}</span>;
}

export function Labeled({ label, hint, children }: { label: string; hint?: string; children: ReactNode }) {
  return (
    <label className="field">
      <span className="field-label">
        {label}
        {hint && <span className="hint">{hint}</span>}
      </span>
      {children}
    </label>
  );
}

export type SelectOption<T extends string | number> = { value: T; label: string };

/**
 * A listbox-backed dropdown so the open menu follows the design system instead
 * of the operating system's native popup. Focus stays on the trigger and the
 * highlighted row is tracked with aria-activedescendant.
 */
export function Select<T extends string | number>({
  value,
  options,
  onChange,
  ariaLabel,
  className,
}: {
  value: T;
  options: readonly SelectOption<T>[];
  onChange: (value: T) => void;
  ariaLabel: string;
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  const [dropUp, setDropUp] = useState(false);
  const [active, setActive] = useState(0);
  const wrap = useRef<HTMLDivElement | null>(null);
  const trigger = useRef<HTMLButtonElement | null>(null);
  const menu = useRef<HTMLUListElement | null>(null);
  const listId = useId();

  const selectedIndex = Math.max(
    0,
    options.findIndex((option) => option.value === value),
  );
  const selected = options[selectedIndex];

  const close = useCallback((refocus = false) => {
    setOpen(false);
    if (refocus) trigger.current?.focus();
  }, []);

  const openMenu = useCallback(() => {
    const rect = trigger.current?.getBoundingClientRect();
    if (rect) {
      setDropUp(window.innerHeight - rect.bottom < 280 && rect.top > 280);
    }
    setActive(selectedIndex);
    setOpen(true);
  }, [selectedIndex]);

  function choose(next: T) {
    onChange(next);
    close(true);
  }

  // Close on outside pointerdown and on Escape from anywhere in the page.
  useEffect(() => {
    if (!open) return;
    function onPointerDown(event: PointerEvent) {
      if (!wrap.current?.contains(event.target as Node)) setOpen(false);
    }
    function onKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") close(true);
    }
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open, close]);

  // Keep the highlighted row inside the scrollable menu.
  useEffect(() => {
    if (!open || !menu.current) return;
    const node = menu.current.querySelector<HTMLElement>(`[data-index="${active}"]`);
    node?.scrollIntoView({ block: "nearest" });
  }, [open, active]);

  function onKeyDown(event: ReactKeyboardEvent<HTMLDivElement>) {
    switch (event.key) {
      case "ArrowDown":
      case "ArrowUp": {
        event.preventDefault();
        if (!open) {
          openMenu();
          return;
        }
        const step = event.key === "ArrowDown" ? 1 : -1;
        setActive((current) => Math.min(options.length - 1, Math.max(0, current + step)));
        return;
      }
      case "Home":
        if (!open) return;
        event.preventDefault();
        setActive(0);
        return;
      case "End":
        if (!open) return;
        event.preventDefault();
        setActive(options.length - 1);
        return;
      case "Enter":
      case " ":
        event.preventDefault();
        if (open && options[active]) choose(options[active].value);
        else openMenu();
        return;
      case "Tab":
        if (open) setOpen(false);
        return;
    }
  }

  return (
    <div
      ref={wrap}
      className={["select", open ? "is-open" : "", className].filter(Boolean).join(" ")}
      onKeyDown={onKeyDown}
    >
      <button
        ref={trigger}
        type="button"
        className="select-trigger"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? listId : undefined}
        aria-activedescendant={open ? `${listId}-${active}` : undefined}
        onClick={() => (open ? close() : openMenu())}
      >
        <span className="sr-only">{ariaLabel}</span>
        <span className="select-value">{selected?.label ?? "—"}</span>
        <IconChevronDown size={15} className="select-caret" />
      </button>
      {open && (
        <ul
          ref={menu}
          id={listId}
          className={`select-menu${dropUp ? " select-menu-up" : ""}`}
          role="listbox"
          aria-label={ariaLabel}
        >
          {options.map((option, index) => (
            <li key={String(option.value)}>
              <div
                id={`${listId}-${index}`}
                data-index={index}
                role="option"
                aria-selected={option.value === value}
                className={`select-option${index === active ? " is-active" : ""}`}
                onMouseDown={(event) => event.preventDefault()}
                onMouseEnter={() => setActive(index)}
                onClick={() => choose(option.value)}
              >
                <span className="select-option-label">{option.label}</span>
                {option.value === value && <IconCheck size={14} />}
              </div>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function Metric({ label, value }: { label: string; value: ReactNode }) {
  return (
    <div className="metric">
      <span className="metric-label">{label}</span>
      <span className="metric-value">{value}</span>
    </div>
  );
}

export function Skeleton({ width = "100%", height = 12 }: { width?: string; height?: number }) {
  return <span className="skeleton" style={{ width, height }} aria-hidden />;
}

/** Placeholder rows that keep the layout stable while a list loads. */
export function ListSkeleton({ rows = 4 }: { rows?: number }) {
  return (
    <div className="skeleton-list" role="status" aria-busy="true">
      <span className="sr-only">Loading…</span>
      {Array.from({ length: rows }).map((_, index) => (
        <div className="skeleton-row" key={index}>
          <Skeleton width="86px" height={20} />
          <Skeleton width={`${62 - index * 6}%`} height={14} />
          <Skeleton width="110px" height={12} />
        </div>
      ))}
    </div>
  );
}

/** Placeholder for a table body while the first request is in flight. */
export function TableSkeleton({ rows = 4, columns = 5 }: { rows?: number; columns?: number }) {
  return (
    <div className="skeleton-table" role="status" aria-busy="true">
      <span className="sr-only">Loading…</span>
      {Array.from({ length: rows }).map((_, rowIndex) => (
        <div className="skeleton-trow" key={rowIndex}>
          {Array.from({ length: columns }).map((__, columnIndex) => (
            <Skeleton key={columnIndex} width={columnIndex === 0 ? "90px" : "100%"} height={13} />
          ))}
        </div>
      ))}
    </div>
  );
}

export function Spinner({ label }: { label?: string }) {
  return (
    <span className="spinner-wrap" role="status">
      <span className="spinner" aria-hidden />
      {label && <span className="muted small">{label}</span>}
    </span>
  );
}

export function CopyButton({ value, label = "Copy" }: { value: string; label?: string }) {
  const [copied, setCopied] = useState(false);
  const timer = useRef<number | undefined>(undefined);
  const toast = useToast();

  useEffect(() => () => window.clearTimeout(timer.current), []);

  async function copy() {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
      timer.current = window.setTimeout(() => setCopied(false), 1500);
    } catch {
      toast.push("Clipboard access was blocked by the browser.", "error");
    }
  }

  return (
    <button className="copy" onClick={() => void copy()} aria-label={`${label}: ${value}`} title={label}>
      {copied ? "Copied" : "Copy"}
    </button>
  );
}

export function money(amount: number | null | undefined): string {
  if (amount === null || amount === undefined) return "—";
  return new Intl.NumberFormat("en-IN", {
    style: "currency",
    currency: "INR",
    maximumFractionDigits: 2,
  }).format(amount);
}

export function timestamp(value: string | null | undefined): string {
  if (!value) return "—";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString();
}

const EXPIRY_WARNING_MS = 24 * 60 * 60 * 1000;

export type ApprovalDeadline = {
  label: string;
  /** Less than a day left: worth surfacing before the reviewer starts. */
  urgent: boolean;
  expired: boolean;
};

/** Human deadline for a pending approval, or null when none was recorded. */
export function approvalDeadline(
  expiresAt: string | null | undefined,
): ApprovalDeadline | null {
  if (!expiresAt) return null;
  const at = new Date(expiresAt).getTime();
  if (Number.isNaN(at)) return null;
  const remaining = at - Date.now();
  if (remaining <= 0) return { label: "expired", urgent: true, expired: true };
  return {
    label: `expires ${relativeTime(expiresAt)}`,
    urgent: remaining <= EXPIRY_WARNING_MS,
    expired: false,
  };
}

export function relativeTime(value: string | null | undefined): string {
  if (!value) return "—";
  const parsed = new Date(value).getTime();
  if (Number.isNaN(parsed)) return value;
  const seconds = Math.round((parsed - Date.now()) / 1000);
  const formatter = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
  const steps: [Intl.RelativeTimeFormatUnit, number][] = [
    ["second", 60],
    ["minute", 60],
    ["hour", 24],
    ["day", 7],
  ];
  let delta = seconds;
  for (const [unit, size] of steps) {
    if (Math.abs(delta) < size) return formatter.format(delta, unit);
    delta = Math.round(delta / size);
  }
  return formatter.format(delta, "week");
}
