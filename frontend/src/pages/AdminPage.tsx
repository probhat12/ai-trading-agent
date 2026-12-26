import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { api } from '../api/client';
import type { AuditEntry, AuthUser } from '../api/contracts';
import { useAuth } from '../auth/AuthContext';
import { EmptyState, ErrorState, LoadingState } from '../components/States';
import { GuestLock } from '../components/GuestPanel';
import { BillingAdminPanel } from './BillingAdminPanel';

const timestamp = (value: string) => new Date(value).toLocaleString();

export function AdminPage() {
  const auth = useAuth();
  const [users, setUsers] = useState<AuthUser[]>([]);
  const [audit, setAudit] = useState<AuditEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [role, setRole] = useState<'admin' | 'viewer'>('viewer');
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const reload = useCallback(() => setRefresh((value) => value + 1), []);

  useEffect(() => {
    if (auth.user?.role !== 'admin') { setLoading(false); return; }
    let active = true;
    setLoading(true); setError(null);
    Promise.all([api.authUsers(), api.authAudit(100)])
      .then(([nextUsers, nextAudit]) => {
        if (!active) return;
        setUsers(nextUsers); setAudit(nextAudit);
      })
      .catch((reason: unknown) => {
        if (active) setError(reason instanceof Error ? reason.message : 'Administration data could not be loaded.');
      })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [refresh, auth.user?.role]);

  async function createUser(event: FormEvent) {
    event.preventDefault();
    setFormError(null); setNotice(null); setSaving(true);
    try {
      if (!auth.csrfToken) throw new Error('Your session expired. Sign in again.');
      const created = await api.authCreateUser({ username: username.trim(), password, role }, auth.csrfToken);
      setUsername(''); setPassword(''); setRole('viewer');
      setNotice(`Account ${created.username} created.`);
      reload();
    } catch (reason) {
      setFormError(reason instanceof Error ? reason.message : 'The account could not be created.');
    } finally {
      setSaving(false);
    }
  }

  async function updateUser(user: AuthUser, body: { role?: 'admin' | 'viewer'; active?: boolean }) {
    setFormError(null); setNotice(null);
    try {
      if (!auth.csrfToken) throw new Error('Your session expired. Sign in again.');
      const updated = await api.authUpdateUser(user.user_id, body, auth.csrfToken);
      setNotice(`${updated.username} updated.`);
      reload();
    } catch (reason) {
      setFormError(reason instanceof Error ? reason.message : 'The account could not be updated.');
    }
  }

  if (!auth.user) {
    return <section className="page-content"><div className="page-heading"><div><span className="eyebrow">Administration</span><h1>Administrator access required</h1></div></div>
      <GuestLock title="Sign in or create an account for administrator access." detail="Only an active administrator can manage accounts and view the audit log." /></section>;
  }
  if (auth.user.role !== 'admin') {
    return <section className="page-content"><div className="page-heading"><div><span className="eyebrow">Administration</span><h1>Administrator access required</h1></div></div>
      <EmptyState title="This workspace is restricted" detail="Only an active administrator can manage accounts and view the audit log." /></section>;
  }

  return <section className="page-content admin-page">
    <div className="page-heading">
      <div><span className="eyebrow">Administration</span><h1>Workspace &amp; security</h1></div>
      <div className="heading-actions"><button className="button button-subtle" onClick={reload} disabled={loading}>Refresh</button></div>
    </div>
    <p className="page-note">Visitors can self-register for a trial, or an administrator can provision a staff account here. Every sign-in, account change, payment and payout is recorded below.</p>

    {formError && <p className="filter-validation" role="alert">{formError}</p>}
    {notice && <p className="admin-notice" role="status">{notice}</p>}

    <div className="admin-grid">
      <section className="panel" aria-labelledby="accounts-title">
        <div className="panel-header"><h2 id="accounts-title">Accounts</h2><span className="panel-meta">{users.length} total</span></div>
        {loading ? <LoadingState label="Loading accounts" /> : error ? <ErrorState detail={error} onRetry={reload} /> :
          users.length === 0 ? <EmptyState title="No accounts" detail="Bootstrap credentials create the first administrator on startup." /> :
          <div className="table-scroll"><table className="admin-table">
            <thead><tr><th scope="col">User</th><th scope="col">Role</th><th scope="col">Status</th><th scope="col">Created</th><th scope="col"><span className="visually-hidden">Actions</span></th></tr></thead>
            <tbody>{users.map((user) => {
              const self = user.user_id === auth.user?.user_id;
              return <tr key={user.user_id}>
                <td><strong>{user.username}</strong>{self && <span className="admin-self"> (you)</span>}</td>
                <td><select aria-label={`Role for ${user.username}`} value={user.role} disabled={self}
                  onChange={(event) => void updateUser(user, { role: event.target.value as 'admin' | 'viewer' })}>
                  <option value="admin">admin</option><option value="viewer">viewer</option>
                </select></td>
                <td><span className={user.active ? 'tone-good-text' : 'whale-muted'}>{user.active ? 'Active' : 'Disabled'}</span></td>
                <td>{timestamp(user.created_at)}</td>
                <td>{self ? <span className="whale-muted">—</span> :
                  <button className="button button-subtle" onClick={() => void updateUser(user, { active: !user.active })}>
                    {user.active ? 'Disable' : 'Enable'}
                  </button>}</td>
              </tr>;
            })}</tbody>
          </table></div>}
      </section>

      <section className="panel" aria-labelledby="create-title">
        <div className="panel-header"><h2 id="create-title">Create account</h2></div>
        <form className="admin-form" onSubmit={(event) => void createUser(event)}>
          <label>Username<input value={username} onChange={(event) => setUsername(event.target.value)} required minLength={3} maxLength={64} autoComplete="off" /></label>
          <label>Password<input type="password" value={password} onChange={(event) => setPassword(event.target.value)} required minLength={12} maxLength={72} autoComplete="new-password" /></label>
          <p className="admin-hint">At least 12 UTF-8 bytes, up to 72. Passwords are salted and hashed; they are never shown again.</p>
          <label>Role<select value={role} onChange={(event) => setRole(event.target.value as 'admin' | 'viewer')}><option value="viewer">viewer</option><option value="admin">admin</option></select></label>
          <button className="button" type="submit" disabled={saving}>{saving ? 'Creating…' : 'Create account'}</button>
        </form>
      </section>
    </div>

    <BillingAdminPanel />

    <section className="panel" aria-labelledby="audit-title">
      <div className="panel-header"><h2 id="audit-title">Security audit log</h2><span className="panel-meta">latest 100 events</span></div>
      {loading ? <LoadingState label="Loading audit log" /> : error ? <ErrorState detail={error} onRetry={reload} /> :
        audit.length === 0 ? <EmptyState title="No events recorded" detail="Sign-ins and account changes will appear here." /> :
        <div className="table-scroll"><table className="admin-table">
          <thead><tr><th scope="col">Time</th><th scope="col">Event</th><th scope="col">Actor</th><th scope="col">Target</th><th scope="col">Detail</th></tr></thead>
          <tbody>{audit.map((entry) => <tr key={entry.audit_id}>
            <td>{timestamp(entry.occurred_at)}</td>
            <td><code className={`audit-event audit-${entry.event.split('.')[0]}`}>{entry.event}</code></td>
            <td>{entry.actor ?? '—'}</td>
            <td>{entry.target ?? '—'}</td>
            <td>{entry.detail ?? '—'}</td>
          </tr>)}</tbody>
        </table></div>}
    </section>
  </section>;
}
