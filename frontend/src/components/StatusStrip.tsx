import type { NewsStatus } from '../api/contracts';

export interface StatusStripProps {
  apiAvailable: boolean | null;
  market: { available: number; stale: number; unavailable: number } | null;
  news: NewsStatus | null;
  newsError: boolean;
  guest?: boolean;
}

function newsLabel(status: NewsStatus | null, failed: boolean) {
  if (failed) return 'News status unavailable';
  if (!status) return 'News status loading';
  if (!status.enabled || status.availability === 'disabled') return 'News collection off';
  if (status.availability === 'available') return `News ready · ${status.cached_item_count} cached`;
  if (status.availability === 'degraded') return `News degraded · ${status.cached_item_count} cached`;
  return `News ${status.availability}`;
}

export function StatusStrip({ apiAvailable, market, news, newsError, guest = false }: StatusStripProps) {
  const connection = apiAvailable === null ? 'Connecting to API' : apiAvailable ? 'API connected' : 'API unavailable';
  const connectionClass = apiAvailable === false ? 'status-offline' : apiAvailable ? 'status-online' : 'status-pending';
  return <div className="status-strip" aria-label="Service status">
    <span className={`status-pill ${connectionClass}`}><span className="status-dot" />{connection}</span>
    <span className="status-divider" aria-hidden="true" />
    <span className="status-detail"><span className="tiny-label">MARKET DATA</span>{guest ? 'Public quotes, movers and charts open' : market ? `${market.available} available · ${market.stale} stale · ${market.unavailable} unavailable` : 'No status recorded yet'}</span>
    <span className="status-divider status-divider-news" aria-hidden="true" />
    <span className="status-detail status-news"><span className="tiny-label">NEWS PROVIDER</span>{guest ? 'Sign in for premium status' : newsLabel(news, newsError)}</span>
  </div>;
}
