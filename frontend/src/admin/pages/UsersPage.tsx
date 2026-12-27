import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { useAdminAuth } from '../AdminContext';
import { adminApi } from '../client';
import { ConfirmDialog, type ConfirmRequest } from '../ConfirmDialog';
import type { UserDetail, UserList } from '../types';

const when = (value: string | null | undefined) => value ? new Date(value).toLocaleString() : '—';

export function UsersPage() {
  const auth = useAdminAuth();
  const [queryInput, setQueryInput] = useState('');
  const [query, setQuery] = useState('');
  const [status, setStatus] = useState('');
  const [role, setRole] = useState('');
  const [verified, setVerified] = useState('');
  const [page, setPage] = useState(1);
  const [data, setData] = useState<UserList | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<UserDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<ConfirmRequest | null>(null);
  const working = useRef(false);
  const [banReason, setBanReason] = useState('');
  const [suspendReason, setSuspendReason] = useState('');
  const [suspendHours, setSuspendHours] = useState('24');
  const [unbanReason, setUnbanReason] = useState('');
  const [grantReason, setGrantReason] = useState('');
  const [grantDays, setGrantDays] = useState('');
  const [revokeReason, setRevokeReason] = useState('');

  const reload = useCallback(() => setRefresh((value) => value + 1), []);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError(null);
    adminApi.users({ query, status, role, verified, page, page_size: 25 })
      .then((next) => { if (active) setData(next); })
      .catch((reason: unknown) => {
        if (active) setError(reason instanceof Error ? reason.message : 'Users could not be loaded.');
      })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [query, status, role, verified, page, refresh]);

  useEffect(() => {
    if (!selectedId) { setDetail(null); return; }
    let active = true;
    setDetailLoading(true);
    setDetailError(null);
    adminApi.user(selectedId)
      .then((next) => { if (active) setDetail(next); })
      .catch((reason: unknown) => {
        if (active) setDetailError(reason instanceof Error ? reason.message : 'Account details could not be loaded.');
      })
      .finally(() => { if (active) setDetailLoading(false); });
    return () => { active = false; };
  }, [selectedId, refresh]);

  function applySearch(event: FormEvent) {
    event.preventDefault();
    setPage(1);
    setQuery(queryInput.trim());
  }

  async function runAction(action: () => Promise<string>) {
    setActionError(null);
    setNotice(null);
    if (!auth.csrfToken) { setActionError('Your session expired. Sign in again.'); return; }
    if (!selectedId) return;
    try {
      setNotice(await action());
      reload();
    } catch (reason) {
      setActionError(reason instanceof Error ? reason.message : 'The account could not be updated.');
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

  function targetLabel() {
    return detail ? `${detail.username} (${detail.user_id})` : selectedId ?? '—';
  }

  function ban() {
    if (!auth.csrfToken || !selectedId) return;
    const reason = banReason.trim();
    if (reason.length < 3) { setActionError('Enter a ban reason (at least 3 characters).'); return; }
    setActionError(null);
    setPending({
      title: 'Ban this account?', confirmLabel: 'Confirm ban',
      details: [
        { label: 'Account', value: targetLabel() },
        { label: 'Action', value: 'Ban with no end date' },
        { label: 'Reason', value: reason },
      ],
      run: () => runAction(async () => {
        await adminApi.restrict(selectedId, { action: 'ban', reason }, auth.csrfToken!);
        setBanReason('');
        return 'Account banned.';
      }),
    });
  }

  function suspend() {
    if (!auth.csrfToken || !selectedId) return;
    const reason = suspendReason.trim();
    const hours = Number(suspendHours);
    if (reason.length < 3) { setActionError('Enter a suspension reason (at least 3 characters).'); return; }
    if (!Number.isInteger(hours) || hours < 1 || hours > 8760) {
      setActionError('Enter a suspension duration between 1 and 8760 hours.'); return;
    }
    setActionError(null);
    setPending({
      title: 'Suspend this account?', confirmLabel: 'Confirm suspension',
      details: [
        { label: 'Account', value: targetLabel() },
        { label: 'Action', value: `Suspend for ${hours} hour(s)` },
        { label: 'Reason', value: reason },
      ],
      run: () => runAction(async () => {
        await adminApi.restrict(selectedId, { action: 'suspend', reason, duration_hours: hours }, auth.csrfToken!);
        setSuspendReason('');
        return 'Account suspended.';
      }),
    });
  }

  function unban() {
    if (!auth.csrfToken || !selectedId) return;
    const reason = unbanReason.trim();
    if (reason.length < 3) { setActionError('Enter an unban reason (at least 3 characters).'); return; }
    setActionError(null);
    setPending({
      title: 'Lift this account restriction?', confirmLabel: 'Confirm unban',
      details: [
        { label: 'Account', value: targetLabel() },
        { label: 'Current restriction', value: detail?.restriction
          ? `${detail.restriction.action} · ${detail.restriction.reason}` : '—' },
        { label: 'Reason', value: reason },
      ],
      run: () => runAction(async () => {
        await adminApi.unban(selectedId, reason, auth.csrfToken!);
        setUnbanReason('');
        return 'Restriction lifted.';
      }),
    });
  }

  function grantPremium() {
    if (!auth.csrfToken || !selectedId) return;
    const reason = grantReason.trim();
    if (reason.length < 3) { setActionError('Enter a grant reason (at least 3 characters).'); return; }
    let days: number | undefined;
    if (grantDays.trim()) {
      days = Number(grantDays);
      if (!Number.isInteger(days) || days < 1 || days > 3650) {
        setActionError('Enter a grant duration between 1 and 3650 days, or leave it blank.'); return;
      }
    }
    setActionError(null);
    setPending({
      title: 'Grant premium access?', confirmLabel: 'Confirm grant',
      details: [
        { label: 'Account', value: targetLabel() },
        { label: 'Duration', value: days === undefined ? 'No expiry' : `${days} day(s)` },
        { label: 'Reason', value: reason },
      ],
      run: () => runAction(async () => {
        await adminApi.grantPremium(selectedId, reason, days, auth.csrfToken!);
        setGrantReason(''); setGrantDays('');
        return 'Premium access granted.';
      }),
    });
  }

  function revokePremium() {
    if (!auth.csrfToken || !selectedId) return;
    const reason = revokeReason.trim();
    if (reason.length < 3) { setActionError('Enter a revoke reason (at least 3 characters).'); return; }
    setActionError(null);
    setPending({
      title: 'Revoke premium access?', confirmLabel: 'Confirm revoke',
      details: [
        { label: 'Account', value: targetLabel() },
        { label: 'Action', value: 'Revoke the active manual premium grant' },
        { label: 'Reason', value: reason },
      ],
      run: () => runAction(async () => {
        await adminApi.revokePremium(selectedId, reason, auth.csrfToken!);
        setRevokeReason('');
        return 'Premium access grant revoked.';
      }),
    });
  }

  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.page_size)) : 1;
  const canRestrict = auth.has('users:restrict') && detail !== null
    && detail.role !== 'admin' && detail.user_id !== auth.user?.user_id;
  const canManagePremium = auth.has('premium:manage') && detail !== null;
  const financialVisible = Boolean(detail && detail.financial_access !== false && detail.entitlement);
  const activeGrant = Boolean(detail?.manual_grant && !detail.manual_grant.revoked_at);

  return <>
    <section className="panel" aria-labelledby="admin-users-title">
      <div className="panel-header">
        <h2 id="admin-users-title">Users</h2>
        <button className="button button-subtle" onClick={reload} disabled={loading}>Refresh</button>
      </div>
      <form className="admin-filters" onSubmit={applySearch}>
        <label>Search users
          <input value={queryInput} onChange={(event) => setQueryInput(event.target.value)}
            placeholder="Username, user ID or email" maxLength={100} />
        </label>
        <label>Account status
          <select value={status} onChange={(event) => { setStatus(event.target.value); setPage(1); }}>
            <option value="">Any</option>
            <option value="active">Active</option>
            <option value="banned">Banned</option>
            <option value="suspended">Suspended</option>
            <option value="disabled">Disabled</option>
          </select>
        </label>
        <label>Role
          <select value={role} onChange={(event) => { setRole(event.target.value); setPage(1); }}>
            <option value="">Any</option>
            <option value="viewer">Viewer</option>
            <option value="admin">Administrator</option>
          </select>
        </label>
        <label>Email verified
          <select value={verified} onChange={(event) => { setVerified(event.target.value); setPage(1); }}>
            <option value="">Any</option>
            <option value="true">Verified</option>
            <option value="false">Not verified</option>
          </select>
        </label>
        <button className="button" type="submit">Search</button>
      </form>
      {error && <p className="filter-validation" role="alert">{error}</p>}
      {loading && <p className="page-note" role="status">Loading users…</p>}
      {!loading && !error && data && data.items.length === 0 &&
        <p className="page-note">No accounts match these filters.</p>}
      {data && data.items.length > 0 && <>
        <div className="table-scroll">
          <table className="admin-table">
            <thead><tr>
              <th scope="col">User</th><th scope="col">Email</th><th scope="col">Status</th>
              <th scope="col">Role</th><th scope="col">Created</th><th scope="col">Actions</th>
            </tr></thead>
            <tbody>{data.items.map((user) => <tr key={user.user_id}>
              <td><strong>{user.username}</strong></td>
              <td>{user.email ?? '—'}</td>
              <td><span className={`tag ${user.account_status === 'active' ? 'tone-good' : 'tone-warn'}`}>
                {user.account_status}</span></td>
              <td>{user.role === 'admin' ? `admin (${user.admin_role ?? 'owner'})` : 'viewer'}</td>
              <td>{when(user.created_at)}</td>
              <td><button className="button button-subtle" onClick={() => {
                setActionError(null); setNotice(null); setSelectedId(user.user_id);
              }}>Details for {user.username}</button></td>
            </tr>)}</tbody>
          </table>
        </div>
        <div className="admin-pagination">
          <button className="button button-subtle" disabled={page <= 1}
            onClick={() => setPage((value) => Math.max(1, value - 1))}>Previous page</button>
          <span className="page-note">Page {data.page} of {totalPages} · {data.total} account(s)</span>
          <button className="button button-subtle" disabled={page >= totalPages}
            onClick={() => setPage((value) => value + 1)}>Next page</button>
        </div>
      </>}
    </section>

    {selectedId && <section className="panel" aria-labelledby="admin-user-detail-title">
      <div className="panel-header">
        <h2 id="admin-user-detail-title">Account details{detail ? ` · ${detail.username}` : ''}</h2>
        <button className="button button-subtle" onClick={() => setSelectedId(null)}>Close details</button>
      </div>
      {detailLoading && <p className="page-note" role="status">Loading account details…</p>}
      {detailError && <p className="filter-validation" role="alert">{detailError}</p>}
      {actionError && <p className="filter-validation" role="alert">{actionError}</p>}
      {notice && <p className="admin-notice" role="status">{notice}</p>}
      {detail && <>
        <dl className="admin-detail-grid">
          <div><dt>User ID</dt><dd><code>{detail.user_id}</code></dd></div>
          <div><dt>Username</dt><dd>{detail.username}</dd></div>
          <div><dt>Email</dt><dd>{detail.email ?? '—'}</dd></div>
          <div><dt>Email verified</dt><dd>{detail.email_verified ? 'Yes' : 'No'}</dd></div>
          <div><dt>Account status</dt><dd>{detail.account_status}</dd></div>
          <div><dt>Role</dt><dd>{detail.role === 'admin' ? `admin (${detail.admin_role ?? 'owner'})` : 'viewer'}</dd></div>
          <div><dt>Account kind</dt><dd>{detail.account_kind ?? '—'}</dd></div>
          <div><dt>Created</dt><dd>{when(detail.created_at)}</dd></div>
          <div><dt>Trial ends</dt><dd>{when(detail.trial_ends_at)}</dd></div>
          {financialVisible && detail.entitlement && <>
            <div><dt>Premium</dt><dd>{detail.entitlement.premium ? 'Yes' : 'No'} ({detail.entitlement.reason})</dd></div>
            <div><dt>Subscription</dt><dd>{detail.subscription
              ? `${detail.subscription.plan} · ${detail.subscription.status}` : 'None'}</dd></div>
          </>}
          <div><dt>Referral code</dt><dd>{detail.referral_code ?? '—'}</dd></div>
          <div><dt>Referred by</dt><dd>{detail.referred_by_user_id ?? '—'}</dd></div>
          <div><dt>Risk status</dt><dd>{detail.risk_status ?? '—'}{detail.risk_reason ? ` (${detail.risk_reason})` : ''}</dd></div>
          {financialVisible && <div><dt>Admin grant</dt><dd>{detail.manual_grant
            ? `${String(detail.manual_grant.reason ?? '')} · by ${String(detail.manual_grant.granted_by ?? '—')}`
              + `${detail.manual_grant.expires_at ? ` · until ${when(String(detail.manual_grant.expires_at))}` : ''}`
            : 'None'}</dd></div>}
        </dl>
        {!financialVisible && <p className="page-note">
          Financial details are hidden for your administrator role.
        </p>}

        {detail.restriction && <div className="admin-action-block">
          <h3>Active restriction</h3>
          <p className="page-note">
            <span className="tag tone-warn">{detail.restriction.action}</span>{' '}
            {detail.restriction.reason} · by {detail.restriction.admin_username} · {when(detail.restriction.created_at)}
            {detail.restriction.expires_at ? ` · ends ${when(detail.restriction.expires_at)}` : ''}
          </p>
        </div>}

        {canRestrict && <div className="admin-action-block">
          <h3>Account restrictions</h3>
          <div className="admin-action-grid">
            <form className="admin-form" onSubmit={(event) => { event.preventDefault(); void ban(); }}>
              <label>Ban reason
                <input value={banReason} onChange={(event) => setBanReason(event.target.value)}
                  minLength={3} maxLength={500} required />
              </label>
              <button className="button button-subtle" type="submit" disabled={busy}>Ban user</button>
            </form>
            <form className="admin-form" onSubmit={(event) => { event.preventDefault(); void suspend(); }}>
              <label>Suspension reason
                <input value={suspendReason} onChange={(event) => setSuspendReason(event.target.value)}
                  minLength={3} maxLength={500} required />
              </label>
              <label>Suspension hours
                <input type="number" min={1} max={8760} value={suspendHours}
                  onChange={(event) => setSuspendHours(event.target.value)} required />
              </label>
              <button className="button button-subtle" type="submit" disabled={busy}>Suspend user</button>
            </form>
            {detail.restriction && <form className="admin-form"
              onSubmit={(event) => { event.preventDefault(); void unban(); }}>
              <label>Unban reason
                <input value={unbanReason} onChange={(event) => setUnbanReason(event.target.value)}
                  minLength={3} maxLength={500} required />
              </label>
              <button className="button" type="submit" disabled={busy}>Unban user</button>
            </form>}
          </div>
        </div>}

        {canManagePremium && <div className="admin-action-block">
          <h3>Premium access</h3>
          <div className="admin-action-grid">
            <form className="admin-form" onSubmit={(event) => { event.preventDefault(); void grantPremium(); }}>
              <label>Grant reason
                <input value={grantReason} onChange={(event) => setGrantReason(event.target.value)}
                  minLength={3} maxLength={500} required />
              </label>
              <label>Grant duration (days)
                <input type="number" min={1} max={3650} placeholder="Leave blank for no expiry"
                  value={grantDays} onChange={(event) => setGrantDays(event.target.value)} />
              </label>
              <button className="button button-subtle" type="submit" disabled={busy}>Grant premium</button>
            </form>
            {activeGrant && <form className="admin-form"
              onSubmit={(event) => { event.preventDefault(); void revokePremium(); }}>
              <label>Revoke reason
                <input value={revokeReason} onChange={(event) => setRevokeReason(event.target.value)}
                  minLength={3} maxLength={500} required />
              </label>
              <button className="button button-subtle" type="submit" disabled={busy}>Revoke premium</button>
            </form>}
          </div>
        </div>}

        <h3>Restriction history</h3>
        {detail.restrictions.length === 0
          ? <p className="page-note">No restrictions recorded.</p>
          : <div className="table-scroll"><table className="admin-table">
            <thead><tr>
              <th scope="col">Action</th><th scope="col">Reason</th><th scope="col">Administrator</th>
              <th scope="col">Created</th><th scope="col">Ends</th><th scope="col">Lifted</th>
            </tr></thead>
            <tbody>{detail.restrictions.map((item) => <tr key={item.restriction_id}>
              <td>{item.action}</td><td>{item.reason}</td><td>{item.admin_username}</td>
              <td>{when(item.created_at)}</td><td>{when(item.expires_at)}</td>
              <td>{item.lifted_at ? `${when(item.lifted_at)} by ${item.lifted_by ?? '—'}` : '—'}</td>
            </tr>)}</tbody>
          </table></div>}

        <h3>Account audit trail</h3>
        {detail.audit.length === 0
          ? <p className="page-note">No audit events for this account.</p>
          : <div className="table-scroll"><table className="admin-table">
            <thead><tr>
              <th scope="col">Time</th><th scope="col">Event</th><th scope="col">Actor</th><th scope="col">Detail</th>
            </tr></thead>
            <tbody>{detail.audit.slice(0, 20).map((entry) => <tr key={entry.audit_id}>
              <td>{when(entry.occurred_at)}</td><td><code>{entry.event}</code></td>
              <td>{entry.actor ?? '—'}</td><td>{entry.detail ?? '—'}</td>
            </tr>)}</tbody>
          </table></div>}
      </>}
    </section>}
    <ConfirmDialog request={pending} busy={busy}
      onCancel={() => { if (!busy) setPending(null); }}
      onConfirm={() => void confirmPending()} />
  </>;
}
