import { Component, type ErrorInfo, type PropsWithChildren, type ReactNode } from "react";

type ErrorBoundaryState = {
  error: Error | null;
};

export class ErrorBoundary extends Component<PropsWithChildren, ErrorBoundaryState> {
  state: ErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error("Unhandled UI error:", error, info.componentStack);
  }

  private handleReset = (): void => {
    this.setState({ error: null });
  };

  render(): ReactNode {
    if (this.state.error) {
      return (
        <section className="page-card error-boundary-card" role="alert">
          <h2>Something went wrong</h2>
          <p className="bins-subtitle">
            {this.state.error.message || "An unexpected error interrupted this view."}
          </p>
          <div className="company-row-actions">
            <button type="button" className="bins-primary-button" onClick={this.handleReset}>
              Try again
            </button>
            <button type="button" onClick={() => window.location.reload()}>
              Reload page
            </button>
          </div>
        </section>
      );
    }

    return this.props.children;
  }
}
