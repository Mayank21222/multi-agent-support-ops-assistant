import { useEffect, useRef, useState } from "react";
import { api, ApiError } from "../api";
import { setToken } from "../auth";
import type { Account, ProfileOption, Session } from "../types";
import { Spinner } from "./ui";

type Mode = "signin" | "signup";

/**
 * Optional sign-in. Guests can always keep using the demo; an account adds a
 * password-protected session and pins every request to one sample customer so
 * two signed-in people never see each other's requests.
 */
export default function SignIn({
  open,
  onClose,
  onSignedIn,
}: {
  open: boolean;
  onClose: () => void;
  onSignedIn: (account: Account) => void;
}) {
  const [mode, setMode] = useState<Mode>("signin");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [customerId, setCustomerId] = useState("");
  const [profiles, setProfiles] = useState<ProfileOption[]>([]);
  const [profilesError, setProfilesError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const dialog = useRef<HTMLDivElement | null>(null);
  const firstField = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!open) return;
    setError(null);
    window.setTimeout(() => firstField.current?.focus(), 20);
  }, [open, mode]);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    api<ProfileOption[]>("/auth/profiles")
      .then((rows) => {
        if (cancelled) return;
        setProfiles(rows);
        setProfilesError(null);
        const firstFree = rows.find((row) => row.available);
        setCustomerId((current) => current || firstFree?.customer_id || "");
      })
      .catch((err: Error) => {
        if (!cancelled) setProfilesError(err.message);
      });
    return () => {
      cancelled = true;
    };
  }, [open]);

  useEffect(() => {
    if (!open) return;
    function onKey(event: KeyboardEvent) {
      if (event.key === "Escape") onClose();
      if (event.key !== "Tab" || !dialog.current) return;
      // Keep Tab inside the dialog; otherwise focus wanders behind the veil.
      const focusable = dialog.current.querySelectorAll<HTMLElement>(
        'button, input, select, [href], [tabindex]:not([tabindex="-1"])',
      );
      if (focusable.length === 0) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      } else if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      }
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      const path = mode === "signin" ? "/auth/login" : "/auth/signup";
      const body =
        mode === "signin"
          ? { email: email.trim(), password }
          : {
              email: email.trim(),
              password,
              display_name: displayName.trim(),
              customer_id: customerId,
            };
      const session = await api<Session>(path, {
        method: "POST",
        body: JSON.stringify(body),
      });
      setToken(session.token);
      onSignedIn(session.account);
      setPassword("");
      onClose();
    } catch (err) {
      const message = err instanceof ApiError ? err.message : "Please try again.";
      setError(
        mode === "signin" && (err as ApiError).status === 401
          ? "That email and password do not match an account."
          : message,
      );
    } finally {
      setBusy(false);
    }
  }

  const freeProfiles = profiles.filter((row) => row.available);
  const canSubmit =
    !busy &&
    email.trim().length >= 5 &&
    password.length >= (mode === "signup" ? 8 : 1) &&
    (mode === "signin" || customerId.length > 0);

  return (
    <div className="modal-veil" onMouseDown={(event) => event.target === event.currentTarget && onClose()}>
      <div
        className="card modal-card"
        role="dialog"
        aria-modal="true"
        aria-labelledby="signin-title"
        ref={dialog}
      >
        <header className="card-head">
          <div>
            <h2 id="signin-title">
              {mode === "signin" ? "Sign in" : "Create an account"}
            </h2>
            <p className="muted">
              {mode === "signin"
                ? "Use the email and password for this demo."
                : "Choose one sample customer. That customer's requests stay private to this account."}
            </p>
          </div>
        </header>

        <div className="inline-form" role="tablist" aria-label="Sign in or create an account">
          <button
            type="button"
            role="tab"
            aria-selected={mode === "signin"}
            className={`btn${mode === "signin" ? " btn-primary" : ""}`}
            onClick={() => setMode("signin")}
          >
            Sign in
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={mode === "signup"}
            className={`btn${mode === "signup" ? " btn-primary" : ""}`}
            onClick={() => setMode("signup")}
          >
            Create account
          </button>
        </div>

        <form onSubmit={submit} className="signin-form">
          {mode === "signup" && (
            <label className="field">
              <span className="field-label">Your name</span>
              <input
                ref={firstField}
                value={displayName}
                onChange={(event) => setDisplayName(event.target.value)}
                autoComplete="name"
                maxLength={60}
                placeholder="How your name should appear"
              />
            </label>
          )}

          <label className="field">
            <span className="field-label">Email</span>
            <input
              ref={mode === "signin" ? firstField : undefined}
              type="email"
              value={email}
              onChange={(event) => setEmail(event.target.value)}
              autoComplete="email"
              required
              minLength={5}
              maxLength={200}
              placeholder="you@example.test"
            />
          </label>

          <label className="field">
            <span className="field-label">
              Password
              {mode === "signup" && <span className="hint">8 characters or more</span>}
            </span>
            <input
              type="password"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              autoComplete={mode === "signin" ? "current-password" : "new-password"}
              required
              minLength={mode === "signup" ? 8 : 1}
              maxLength={200}
              placeholder={mode === "signup" ? "Choose a password" : "Your password"}
            />
          </label>

          {mode === "signup" && (
            <label className="field">
              <span className="field-label">
                Sample customer
                <span className="hint">the requests this account can see</span>
              </span>
              <select
                value={customerId}
                onChange={(event) => setCustomerId(event.target.value)}
                required
              >
                {freeProfiles.length === 0 && <option value="">All sample customers are taken</option>}
                {freeProfiles.map((row) => (
                  <option key={row.customer_id} value={row.customer_id}>
                    {row.name}
                    {row.plan ? ` — ${row.plan}` : ""}
                  </option>
                ))}
              </select>
            </label>
          )}

          {profilesError && mode === "signup" && (
            <p className="field-error" role="alert">
              Could not load the sample customers. {profilesError}
            </p>
          )}
          {error && (
            <p className="field-error" role="alert">
              {error}
            </p>
          )}

          <div className="inline-form">
            <button className="btn btn-primary" type="submit" disabled={!canSubmit}>
              {busy ? <Spinner /> : null}
              {mode === "signin" ? "Sign in" : "Create account"}
            </button>
            <button className="btn" type="button" onClick={onClose}>
              Cancel
            </button>
            <button className="btn btn-ghost" type="button" onClick={onClose}>
              Continue as guest
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
