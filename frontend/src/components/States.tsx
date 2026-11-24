import type { ReactNode } from 'react';

export function LoadingState({ label = 'Loading data' }: { label?: string }) {
  return <div className="state state-loading" role="status"><span className="spinner" aria-hidden="true" />{label}</div>;
}

export function EmptyState({ title, detail }: { title: string; detail?: string }) {
  return <div className="state state-empty"><span className="state-mark" aria-hidden="true">—</span><strong>{title}</strong>{detail && <p>{detail}</p>}</div>;
}

export function ErrorState({ title = 'Could not load data', detail, onRetry }: {
  title?: string; detail: string; onRetry?: () => void;
}) {
  return <div className="state state-error" role="alert"><strong>{title}</strong><p>{detail}</p>{onRetry && <button className="button button-subtle" onClick={onRetry}>Try again</button>}</div>;
}

export function OfflineState({ children }: { children?: ReactNode }) {
  return <span className="status-pill status-offline"><span className="status-dot" />{children ?? 'API offline'}</span>;
}
