// Thin HTTP client. All workflow logic belongs to the FastAPI service; the
// console only renders responses and forwards reviewer decisions.

import { clearToken, getToken } from "./auth";

const BASE = (import.meta.env.VITE_API_BASE ?? "/api").replace(/\/$/, "");
const KEY_STORAGE = "support-ops.api-key";
const DEFAULT_TIMEOUT_MS = 130_000;

/**
 * Read the access key typed into this tab.
 *
 * There is deliberately no build-time key: anything in a static bundle is
 * public, so a deployment that needs a key asks the reviewer to paste it at
 * runtime and keeps it in this tab only.
 */
export function getApiKey(): string | undefined {
  try {
    const stored = sessionStorage.getItem(KEY_STORAGE)?.trim();
    if (stored) return stored;
  } catch {
    /* storage may be unavailable */
  }
  return undefined;
}

/** Store or clear the API key used for this tab. */
export function setApiKey(value: string | null): void {
  try {
    if (value && value.trim()) {
      sessionStorage.setItem(KEY_STORAGE, value.trim());
    } else {
      sessionStorage.removeItem(KEY_STORAGE);
    }
  } catch {
    /* ignore */
  }
}

export const API_BASE = BASE;

export class ApiError extends Error {
  readonly status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
    this.name = "ApiError";
  }
}

function plainValidation(message: string): string {
  return message
    .replace(
      /^String should have at least (\d+) characters?$/i,
      "must be at least $1 characters long",
    )
    .replace(
      /^String should have at most (\d+) characters?$/i,
      "must be at most $1 characters long",
    )
    .replace(/^Field required$/i, "is required")
    .replace(/^String should match pattern.*$/i, "has an unexpected format")
    .replace(/^Input should be .*$/i, "is not valid");
}

function describeDetail(detail: unknown): string {
  if (typeof detail === "string") return detail;
  // Validation errors are a list of {loc, msg, type}.
  if (Array.isArray(detail)) {
    const parts = detail
      .map((item) => {
        if (!item || typeof item !== "object") return null;
        const entry = item as { loc?: unknown[]; msg?: string };
        const field = Array.isArray(entry.loc)
          ? entry.loc
              .filter((part) => part !== "body")
              .join(".")
              .replace(/_/g, " ")
          : "";
        return entry.msg
          ? `${field ? `${field}: ` : ""}${plainValidation(entry.msg)}`
          : null;
      })
      .filter(Boolean);
    if (parts.length > 0) return parts.join("; ");
  }
  return "";
}

/** Turn an HTTP status and any server detail into a sentence a person can act on. */
function friendlyError(status: number, detail: unknown): string {
  const text = describeDetail(detail).trim();
  if (status === 401) return "The access key is missing or not valid.";
  if (status === 403) {
    return text && text !== "Forbidden" ? text : "You do not have access to that.";
  }
  if (status === 404) {
    return text && text !== "Not Found" ? text : "That item could not be found.";
  }
  if (status === 413) return "The message is too long. Shorten it and try again.";
  if (status === 429) return "Too many requests. Wait a moment and try again.";
  if (status >= 500) return "The service had a problem. Please try again shortly.";
  return text || "Something went wrong. Please try again.";
}

export async function api<T>(
  path: string,
  init?: RequestInit & { timeoutMs?: number },
): Promise<T> {
  const { timeoutMs = DEFAULT_TIMEOUT_MS, ...rest } = init ?? {};
  const headers: Record<string, string> = {
    Accept: "application/json",
    ...((rest.headers as Record<string, string>) ?? {}),
  };
  // Only declare a JSON body when there is one, so GET requests stay simple
  // requests and skip the browser's CORS preflight.
  if (rest.body !== undefined && headers["Content-Type"] === undefined) {
    headers["Content-Type"] = "application/json";
  }
  const apiKey = getApiKey();
  if (apiKey) {
    headers["X-API-Key"] = apiKey;
  }
  // Sign-in endpoints must work with a stale token still in storage, otherwise
  // an expired session would block the request that replaces it.
  const token = path.startsWith("/auth/login") || path.startsWith("/auth/signup")
    ? null
    : getToken();
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }

  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  let response: Response;
  try {
    response = await fetch(`${BASE}${path}`, { ...rest, headers, signal: controller.signal });
  } catch (error) {
    if ((error as Error).name === "AbortError") {
      throw new ApiError(
        0,
        `The service did not answer within ${Math.round(timeoutMs / 1000)}s. Please try again.`,
      );
    }
    throw new ApiError(0, "We could not reach the service. Check that it is running and try again.");
  } finally {
    window.clearTimeout(timer);
  }

  if (!response.ok) {
    // An expired or revoked session must not leave the console pretending to be
    // signed in: drop the token and let the app fall back to guest mode with a
    // plain explanation. A failed sign-in (no token yet) is left alone.
    if (response.status === 401 && token) {
      clearToken("expired");
    }
    let detail: unknown = response.statusText;
    try {
      const body = await response.json();
      detail = body?.detail ?? body;
    } catch {
      // Non-JSON error body (proxy or platform error): keep the status text.
    }
    throw new ApiError(response.status, friendlyError(response.status, detail));
  }

  if (response.status === 204) {
    return undefined as T;
  }
  const text = await response.text();
  if (!text) return undefined as T;
  try {
    return JSON.parse(text) as T;
  } catch {
    // A proxy or platform error page can return 200 with HTML. Fail with a
    // readable message instead of an unhandled SyntaxError in the React tree.
    throw new ApiError(
      response.status,
      "The service returned an unexpected response. Please try again.",
    );
  }
}

/** Apply a pending decision on a fresh serverless instance. */
export function replayApprovalDecision<T>(
  token: string,
  decision: "approve" | "reject",
  note: string,
): Promise<T> {
  return api<T>("/approvals/replay-decision", {
    method: "POST",
    body: JSON.stringify({
      token,
      decision,
      decided_by: "Console reviewer",
      note,
    }),
  });
}
