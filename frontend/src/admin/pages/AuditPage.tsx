import { useCallback, useEffect, useState } from 'react';
import { adminApi } from '../client';
import type { AuditEntry } from '../types';

const when = (value: string) => new Date(value).toLocaleString();

export function AuditPage() {
  const [entries, setEntries] = useState<AuditEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [refresh, setRefresh] = useState(0);
  const reload = useCallback(() => setRefresh((value) => value + 1), []);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError(null);
    adminApi.audit(200)
      .then((items) => { if (active) setEntries(items); })
      .catch((reason: unknown) => {
        if (active) setError(reason instanceof Error ? reason.message : 'The audit log could not be loaded.');
      })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [refresh]);

  return <section className="panel" aria-labelledby="admin-audit-title">
    <div className="panel-header">
      <h2 id="admin-audit-title">Security audit log</h2>
      <button className="button button-subtle" onClick={reload} disabled={loading}>Refresh</button>
    </div>
    {loading && <p className="page-note" role="status">Loading audit log…</p>}
    {error && <p className="filter-validation" role="alert">{error}</p>}
    {!loading && !error && entries.length === 0 &&
      <p className="page-note">No audit events recorded.</p>}
    {entries.length > 0 && <div className="table-scroll">
      <table className="admin-table">
        <thead><tr>
          <th scope="col">Time</th><th scope="col">Event</th><th scope="col">Actor</th>
          <th scope="col">Target</th><th scope="col">Address</th><th scope="col">Detail</th>
        </tr></thead>
        <tbody>{entries.map((entry) => <tr key={entry.audit_id}>
          <td>{when(entry.occurred_at)}</td>
          <td><code className={`audit-event audit-${entry.event.split('.')[0]}`}>{entry.event}</code></td>
          <td>{entry.actor ?? '—'}</td>
          <td>{entry.target ?? '—'}</td>
          <td>{entry.address ?? '—'}</td>
          <td>{entry.detail ?? '—'}</td>
        </tr>)}</tbody>
      </table>
    </div>}
  </section>;
}
