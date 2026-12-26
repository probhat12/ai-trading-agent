import { Link, useLocation } from 'react-router-dom';

/**
 * Polished sign-in preview for protected content while keeping the page visible.
 * The links carry the current path so sign-in returns the visitor to the page
 * they asked for.
 */
export function GuestLock({ title, detail, compact = false }: {
  title: string;
  detail: string;
  compact?: boolean;
}) {
  const location = useLocation();
  const next = `${location.pathname}${location.search}`;
  const nextParam = next === '/' ? '' : `?next=${encodeURIComponent(next)}`;
  return <section className={`guest-lock${compact ? ' is-compact' : ''}`} aria-label={title}>
    <div className="guest-lock-icon" aria-hidden="true">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
        <rect x="5" y="11" width="14" height="10" rx="2" />
        <path d="M8 11V8a4 4 0 0 1 8 0v3" />
      </svg>
    </div>
    <span className="eyebrow">MEMBERS FEATURE</span>
    <h2>{title}</h2>
    <p>{detail}</p>
    <div className="guest-lock-actions">
      <Link className="button button-primary" to={`/register${nextParam}`}>Create account</Link>
      <Link className="button" to={`/login${nextParam}`}>Sign in</Link>
    </div>
  </section>;
}
