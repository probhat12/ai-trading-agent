import { useState } from 'react';
import { AdminAuthProvider, useAdminAuth } from './AdminContext';
import { AdminLogin } from './pages/AdminLogin';
import { AdministratorsPage } from './pages/AdministratorsPage';
import { AuditPage } from './pages/AuditPage';
import { BillingPage } from './pages/BillingPage';
import { DashboardPage } from './pages/DashboardPage';
import { UsersPage } from './pages/UsersPage';

type Section = 'overview' | 'users' | 'audit' | 'billing' | 'administrators';

const ROLE_LABEL: Record<string, string> = {
  owner: 'Owner',
  finance: 'Finance administrator',
  support: 'Support administrator',
};

function AdminShell() {
  const auth = useAdminAuth();
  const [section, setSection] = useState<Section>('overview');
  const [logoutError, setLogoutError] = useState<string | null>(null);

  if (auth.checking) {
    return <main className="admin-auth-shell"><p className="page-note" role="status">Checking administrator session…</p></main>;
  }
  if (!auth.user) return <AdminLogin />;

  const sections: { key: Section; label: string }[] = [
    ...(auth.has('dashboard:read') ? [{ key: 'overview' as const, label: 'Overview' }] : []),
    ...(auth.has('users:read') ? [{ key: 'users' as const, label: 'Users' }] : []),
    ...(auth.has('billing:manage') ? [{ key: 'billing' as const, label: 'Billing' }] : []),
    ...(auth.has('admins:manage') ? [{ key: 'administrators' as const, label: 'Administrators' }] : []),
    ...(auth.has('audit:read') ? [{ key: 'audit' as const, label: 'Audit log' }] : []),
  ];
  const active = sections.some((item) => item.key === section) ? section : sections[0]?.key ?? 'overview';

  return <div className="admin-app">
    <header className="admin-header">
      <div>
        <span className="eyebrow">BANKRUPT AI · ADMINISTRATION</span>
        <h1>Admin control panel</h1>
      </div>
      <div className="admin-header-right">
        <span className="local-badge">
          <span className="status-dot" />
          {auth.user.username} · {ROLE_LABEL[auth.user.admin_role ?? 'owner'] ?? 'Owner'}
        </span>
        <button className="button button-subtle" onClick={() => {
          setLogoutError(null);
          void auth.logout().catch((error: unknown) => {
            setLogoutError(error instanceof Error ? error.message : 'Sign-out failed.');
          });
        }}>Sign out</button>
      </div>
    </header>
    {logoutError && <p className="filter-validation" role="alert">{logoutError}</p>}
    <nav className="admin-nav" aria-label="Administration sections">
      {sections.map((item) => <button key={item.key} type="button"
        className={`button${active === item.key ? '' : ' button-subtle'}`}
        aria-current={active === item.key ? 'page' : undefined}
        onClick={() => setSection(item.key)}>{item.label}</button>)}
    </nav>
    <main className="admin-content">
      {active === 'overview' && <DashboardPage />}
      {active === 'users' && <UsersPage />}
      {active === 'billing' && <BillingPage />}
      {active === 'administrators' && <AdministratorsPage />}
      {active === 'audit' && <AuditPage />}
    </main>
  </div>;
}

export function AdminApp() {
  return <AdminAuthProvider><AdminShell /></AdminAuthProvider>;
}
