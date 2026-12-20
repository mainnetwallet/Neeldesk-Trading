import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { App } from './App';
import { ErrorBoundary } from './components/ErrorBoundary';
import { applyMockUrlScenario, mockEnabled } from './api/mock';
import './index.css';

// Applied before first render so `?scenario=stale` etc. are in effect immediately.
applyMockUrlScenario();

if (mockEnabled()) {
  // Test-only notice; never printed in a real deployment.
  console.warn('[NEELDESK] MOCK MODE — every API and WebSocket response comes from src/api/mockFixtures.ts');
}

const container = document.getElementById('root');
if (!container) throw new Error('#root container is missing from index.html');

createRoot(container).render(
  <StrictMode>
    <ErrorBoundary>
      <App />
    </ErrorBoundary>
  </StrictMode>,
);
