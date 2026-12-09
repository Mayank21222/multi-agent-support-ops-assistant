// Thin HTTP client. All workflow logic belongs to the FastAPI service; the
// console only renders responses and forwards reviewer decisions.

const BASE = (import.meta.env.VITE_API_BASE ?? "/api").replace(/\/$/, "");
const ENV_API_KEY = (import.meta.env.VITE_API_KEY as string | undefined)?.trim() || undefined;
const KEY_STORAGE = "support-ops.api-key";
const DEFAULT_TIMEOUT_MS = 130_000;

/** Read the API key from this tab's storage, falling back to the build-time key. */
export function getApiKey(): string | undefined {
  try {
    const stored = sessionStorage.getItem(KEY_STORAGE)?.trim();
    if (stored) return stored;
  } catch {
    /* storage may be unavailable */
  }
  return ENV_API_KEY;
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

function describeDetail(detail: unknown): string {
  if (typeof detail === "string") return detail;
  // FastAPI validation errors are a list of {loc, msg, type}.
  if (Array.isArray(detail)) {
    const parts = detail
      .map((item) => {
        if (!item || typeof item !== "object") return null;
        const entry = item as { loc?: unknown[]; msg?: string };
        const field = Array.isArray(entry.loc) ? entry.loc.filter((part) => part !== "body").join(".") : "";
        return entry.msg ? `${field ? `${field}: ` : ""}${entry.msg}` : null;
      })
      .filter(Boolean);
    if (parts.length > 0) return parts.join("; ");
  }
  try {
    return JSON.stringify(detail);
  } catch {
    return String(detail);
  }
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

  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  let response: Response;
  try {
    response = await fetch(`${BASE}${path}`, { ...rest, headers, signal: controller.signal });
  } catch (error) {
    if ((error as Error).name === "AbortError") {
      throw new ApiError(0, `The API did not answer within ${Math.round(timeoutMs / 1000)}s.`);
    }
    throw new ApiError(0, `Cannot reach the API: ${(error as Error).message}`);
  } finally {
    window.clearTimeout(timer);
  }

  if (!response.ok) {
    let detail: unknown = response.statusText;
    try {
      const body = await response.json();
      detail = body?.detail ?? body;
    } catch {
      // Non-JSON error body (proxy or platform error): keep the status text.
    }
    throw new ApiError(response.status, `${response.status}: ${describeDetail(detail)}`);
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
      `${response.status}: The API returned a non-JSON response.`,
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
