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
              <h1>Something on this page broke</h1>
              <p className="muted">
                Nothing was sent to the service from this screen. Reloading starts a
                fresh conversation; if the error repeats, copy the message below.
              </p>
              <pre className="code-block">{this.state.error.message}</pre>
              <div className="inline-form">
                <button className="btn btn-primary" onClick={() => window.location.reload()}>
                  Reload page
                </button>
              </div>
            </div>
          </div>
        </main>
      </div>
    );
  }
}
