import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { useAdminAuth } from '../AdminContext';
import { adminApi } from '../client';
import { ConfirmDialog, type ConfirmRequest } from '../ConfirmDialog';
import type { AdminRole, AdministratorAccount } from '../types';

const when = (value: string) => new Date(value).toLocaleString();

export function AdministratorsPage() {
  const auth = useAdminAuth();
  const [accounts, setAccounts] = useState<AdministratorAccount[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [adminRole, setAdminRole] = useState<AdminRole>('support');
  const [saving, setSaving] = useState(false);
  const [pending, setPending] = useState<ConfirmRequest | null>(null);
  const [busy, setBusy] = useState(false);
  const savingRef = useRef(false);
  const working = useRef(false);
  const reload = useCallback(() => setRefresh((value) => value + 1), []);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError(null);
    adminApi.administrators()
      .then((items) => { if (active) setAccounts(items); })
      .catch((reason: unknown) => {
        if (active) setError(reason instanceof Error ? reason.message : 'Administrators could not be loaded.');
      })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [refresh]);

  async function create(event: FormEvent) {
    event.preventDefault();
    if (savingRef.current) return;
    setError(null); setNotice(null);
    if (!auth.csrfToken) { setError('Your session expired. Sign in again.'); return; }
    savingRef.current = true;
    setSaving(true);
    try {
      const created = await adminApi.createAdministrator(
        { username: username.trim(), password, role: 'admin', admin_role: adminRole }, auth.csrfToken);
      setUsername(''); setPassword(''); setAdminRole('support');
      setNotice(`Administrator ${created.username} created.`);
      reload();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'The administrator could not be created.');
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  }

  async function confirmPending() {
    if (!pending || working.current) return;
    working.current = true;
    setBusy(true);
    const request = pending;
    try {
      await request.run();
    } finally {
      working.current = false;
      setBusy(false);
      setPending(null);
    }
  }

  function update(account: AdministratorAccount, body: { admin_role?: AdminRole; active?: boolean }) {
    setError(null); setNotice(null);
    if (!auth.csrfToken) { setError('Your session expired. Sign in again.'); return; }
    const currentRole = account.admin_role ?? 'owner';
    const title = body.admin_role
      ? 'Change administrator role?'
      : body.active === true ? 'Enable administrator?' : 'Disable administrator?';
    const actionLabel = body.admin_role
      ? 'Confirm role change'
      : body.active === true ? 'Confirm enable' : 'Confirm disable';
    setPending({
      title, confirmLabel: actionLabel,
      details: [
        { label: 'Administrator', value: `${account.username} (${account.user_id})` },
        { label: 'Action', value: body.admin_role
          ? `Role changes from ${currentRole} to ${body.admin_role}`
          : body.active === true
            ? 'Enable sign-in and administrator access'
            : 'Disable sign-in and administrator access' },
      ],
      run: async () => {
        try {
          const updated = await adminApi.updateAdministrator(account.user_id, body, auth.csrfToken!);
          setNotice(`${updated.username} updated.`);
          reload();
        } catch (reason) {
          setError(reason instanceof Error ? reason.message : 'The administrator could not be updated.');
        }
      },
    });
  }

  return <section className="panel" aria-labelledby="admin-accounts-title">
    <div className="panel-header">
      <h2 id="admin-accounts-title">Administrators</h2>
      <button className="button button-subtle" onClick={reload} disabled={loading}>Refresh</button>
    </div>
    {error && <p className="filter-validation" role="alert">{error}</p>}
    {notice && <p className="admin-notice" role="status">{notice}</p>}
    {loading && <p className="page-note" role="status">Loading administrators…</p>}
    {!loading && <div className="table-scroll">
      <table className="admin-table">
        <thead><tr>
          <th scope="col">Administrator</th><th scope="col">Admin role</th>
          <th scope="col">Status</th><th scope="col">Created</th><th scope="col">Actions</th>
        </tr></thead>
        <tbody>{accounts.map((account) => {
          const self = account.user_id === auth.user?.user_id;
          return <tr key={account.user_id}>
            <td><strong>{account.username}</strong>{self && <span className="admin-self"> (you)</span>}</td>
            <td>{account.role === 'admin'
              ? <select aria-label={`Administrator role for ${account.username}`}
                value={account.admin_role ?? 'owner'} disabled={self}
                onChange={(event) => void update(account, { admin_role: event.target.value as AdminRole })}>
                <option value="owner">owner</option>
                <option value="finance">finance</option>
                <option value="support">support</option>
              </select>
              : <span>viewer</span>}</td>
            <td><span className={account.active ? 'tone-good-text' : 'whale-muted'}>
              {account.active ? 'Active' : 'Disabled'}</span></td>
            <td>{when(account.created_at)}</td>
            <td>{self || account.role !== 'admin' ? <span className="whale-muted">—</span>
              : <button className="button button-subtle"
                onClick={() => void update(account, { active: !account.active })}>
                {account.active ? `Disable ${account.username}` : `Enable ${account.username}`}
              </button>}</td>
          </tr>;
        })}</tbody>
      </table>
    </div>}

    <h3>Create administrator</h3>
    <form className="admin-form admin-create-admin" onSubmit={(event) => void create(event)}>
      <label>New administrator username
        <input value={username} onChange={(event) => setUsername(event.target.value)}
          required minLength={3} maxLength={64} autoComplete="off" />
      </label>
      <label>New administrator password
        <input type="password" value={password} onChange={(event) => setPassword(event.target.value)}
          required minLength={12} maxLength={72} autoComplete="new-password" />
      </label>
      <p className="admin-hint">At least 12 UTF-8 bytes, up to 72. Passwords are salted and hashed.</p>
      <label>New administrator role
        <select value={adminRole} onChange={(event) => setAdminRole(event.target.value as AdminRole)}>
          <option value="owner">owner</option>
          <option value="finance">finance</option>
          <option value="support">support</option>
        </select>
      </label>
      <button className="button" type="submit" disabled={saving}>
        {saving ? 'Creating…' : 'Create administrator'}
      </button>
    </form>
    <ConfirmDialog request={pending} busy={busy}
      onCancel={() => { if (!busy) setPending(null); }}
      onConfirm={() => void confirmPending()} />
  </section>;
}
