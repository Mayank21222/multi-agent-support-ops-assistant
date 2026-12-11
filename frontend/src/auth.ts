// Account session for this browser.
//
// The token is a short-lived signed claim, not a password: it is kept in
// localStorage so a page refresh does not sign the reviewer out, and it is
// dropped the moment the API says it is no longer valid.

const TOKEN_KEY = "support-ops.account-token";

/** Fired when the API rejects a token, so the console can show guest mode. */
export const SIGNED_OUT_EVENT = "support-ops:signed-out";

export function getToken(): string | null {
  try {
    return window.localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setToken(value: string | null): void {
  try {
    if (value && value.trim()) {
      window.localStorage.setItem(TOKEN_KEY, value.trim());
    } else {
      window.localStorage.removeItem(TOKEN_KEY);
    }
  } catch {
    /* storage may be unavailable */
  }
}

/** Clear the stored session and let the console react once. */
export function clearToken(reason = "expired"): void {
  const had = Boolean(getToken());
  setToken(null);
  if (had) {
    window.dispatchEvent(new CustomEvent(SIGNED_OUT_EVENT, { detail: { reason } }));
  }
}
