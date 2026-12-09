// A page reload starts a new session on purpose: the conversation, filters and
// approvals on screen are not restored from localStorage. Only a stale key from
// an older build is removed, so an earlier visit cannot reappear.

const LEGACY_KEY = "support-ops.session.v1";

/** Remove any conversation saved by an older build of the console. */
export function clearSession(): void {
  try {
    window.localStorage.removeItem(LEGACY_KEY);
  } catch {
    /* storage is unavailable (private mode): nothing to clear */
  }
}
