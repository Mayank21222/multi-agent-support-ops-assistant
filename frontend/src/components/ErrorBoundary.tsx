import { Component, type ErrorInfo, type ReactNode } from "react";

/** Keep a render error from blanking the whole console. */
export default class ErrorBoundary extends Component<
  { children: ReactNode },
  { error: Error | null }
> {
  state: { error: Error | null } = { error: null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    // The console is a thin client; surface the failure in the devtools rather
    // than hiding it. No request or customer data is written to the log.
    console.error("Console render failed", error, info.componentStack);
  }

  render() {
    if (!this.state.error) return this.props.children;
    return (
      <div className="app">
        <main className="main">
          <div className="main-inner">
            <div className="card" role="alert">
              <h1>Something in the console broke</h1>
              <p className="muted">
                The API and any saved conversation are untouched. Reload to
                restore the last synced view, or start a new session if the
                problem repeats.
              </p>
              <pre className="code-block">{this.state.error.message}</pre>
              <div className="inline-form">
                <button className="btn btn-primary" onClick={() => window.location.reload()}>
                  Reload console
                </button>
                <button
                  className="btn"
                  onClick={() => {
                    try {
                      window.localStorage.removeItem("support-ops.session.v1");
                    } catch {
                      /* storage may be unavailable */
                    }
                    window.location.reload();
                  }}
                >
                  Clear saved session and reload
                </button>
              </div>
            </div>
          </div>
        </main>
      </div>
    );
  }
}
