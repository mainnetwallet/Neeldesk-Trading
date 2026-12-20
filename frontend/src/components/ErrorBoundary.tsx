import { Component, type ErrorInfo, type ReactNode } from 'react';

interface Props {
  children: ReactNode;
}

interface State {
  error: Error | null;
}

/**
 * Last line of defence: a render error in any panel shows the message and a reload button
 * instead of unmounting the whole app into a blank screen.
 */
export class ErrorBoundary extends Component<Props, State> {
  override state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  override componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error('[NEELDESK] render error', error, info.componentStack);
  }

  override render() {
    const { error } = this.state;
    if (!error) return this.props.children;
    return (
      <div role="alert" className="p-4 text-ink bg-bg h-screen overflow-auto" data-testid="error-boundary">
        <h1 className="text-base font-semibold mb-2">NEELDESK UI error</h1>
        <pre className="text-xs whitespace-pre-wrap break-words mb-3">{error.message}</pre>
        <button type="button" className="border border-line px-3 py-1" onClick={() => window.location.reload()}>
          Reload
        </button>
      </div>
    );
  }
}
