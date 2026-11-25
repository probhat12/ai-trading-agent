import { useState } from 'react';
import { NavLink, Navigate, Route, Routes, useLocation } from 'react-router-dom';
import { DashboardPage } from '../pages/DashboardPage';
import { PlaceholderPage } from '../pages/PlaceholderPage';
import { SignalsPage } from '../pages/SignalsPage';
import { SignalDetailPage } from '../pages/SignalDetailPage';
import { AnalyticsPage } from '../pages/AnalyticsPage';
import { WhalesPage } from '../pages/WhalesPage';
import { navigation } from './navigation';
import { AuthProvider, useAuth } from '../auth/AuthContext';
import { LoginPage } from '../auth/LoginPage';

function Glyph({ name }: { name: string }) {
  const paths: Record<string, string> = {
    grid: 'M4 4h6v6H4z M14 4h6v6h-6z M4 14h6v6H4z M14 14h6v6h-6z',
    pulse: 'M3 12h4l3-7 4 14 3-7h4',
    news: 'M5 4h14v16H5z M8 8h8 M8 12h8 M8 16h5',
    chart: 'M4 19V5 M4 19h17 M8 15l3-4 3 2 5-7',
    whale: 'M3 12c0-4 3-7 8-7 4 0 7 2 8 5l2-2v6l-3-1c-1 4-4 7-8 7-4 0-7-3-7-8z M8 10h.01 M14 10h.01 M6 18l-2 2 M17 18l2 2',
  };
  return <svg className="nav-icon" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round"><path d={paths[name] ?? paths.grid} /></svg>;
}

function SidebarNav() {
  return <nav className="sidebar-nav" aria-label="Primary navigation">
    {navigation.map((item) => <NavLink key={item.to} to={item.to} end={item.to === '/'} className={({ isActive }) => `nav-link${isActive ? ' is-active' : ''}`}>
      <Glyph name={item.icon} /><span>{item.label}</span>
    </NavLink>)}
  </nav>;
}

function pageTitle(path: string) {
  const page = navigation.find((item) => item.to === path || (item.to === '/signals' && path.startsWith('/signals/')));
  return page?.label ?? 'Dashboard';
}

export function App() {
  return <AuthProvider><AuthenticatedApp /></AuthProvider>;
}

function AuthenticatedApp() {
  const location = useLocation();
  const title = pageTitle(location.pathname);
  const auth = useAuth();
  const [logoutError, setLogoutError] = useState<string | null>(null);
  if (auth.checking) return <main className="auth-page"><p role="status">Checking secure session…</p></main>;
  if (auth.unavailable) return <main className="auth-page"><section className="auth-card"><h1>Sign-in service unavailable</h1><p>{auth.unavailable}</p><button className="button" onClick={auth.refresh}>Retry</button></section></main>;
  if (!auth.user) return <LoginPage />;
  return <div className="app-frame">
    <aside className="sidebar">
      <a className="brand" href="/" aria-label="Signal Desk home">
        <span className="brand-mark" aria-hidden="true"><span /><span /><span /></span>
        <span className="brand-copy"><strong>Signal Desk</strong><small>MARKET INTELLIGENCE</small></span>
      </a>
      <div className="workspace-label">WORKSPACE</div>
      <SidebarNav />
      <div className="sidebar-bottom">
        <div className="analysis-note"><span className="note-icon">◈</span><div><strong>Analysis only</strong><small>No trading or account access</small></div></div>
        <span className="sidebar-version">AI TRADING SIGNAL AGENT <span>·</span> 0.1</span>
      </div>
    </aside>
    <main className="main-area">
      <header className="topbar">
        <div className="mobile-brand"><span className="brand-mark" aria-hidden="true"><span /><span /><span /></span><strong>Signal Desk</strong></div>
        <div className="breadcrumb"><span>Workspace</span><span className="breadcrumb-sep">/</span><strong>{title}</strong></div>
        <div className="topbar-right"><span className="local-badge"><span className="status-dot" />{auth.user.username}</span><span className="analysis-badge">READ ONLY</span><button className="button button-subtle auth-logout" onClick={() => { setLogoutError(null); void auth.logout().catch((error: unknown) => setLogoutError(error instanceof Error ? error.message : 'Sign-out failed.')); }}>Sign out</button></div>
      </header>
      <div className="mobile-nav"><SidebarNav /></div>
      {logoutError && <p className="auth-inline-error" role="alert">{logoutError}</p>}
      <Routes>
        <Route path="/" element={<DashboardPage />} />
        <Route path="/signals" element={<SignalsPage />} />
        <Route path="/signals/:signalId" element={<SignalDetailPage />} />
        <Route path="/news" element={<PlaceholderPage title="News intelligence" eyebrow="MARKET CONTEXT" description="News event browsing is planned for Stage 7C. Provider status is available on the dashboard." />} />
        <Route path="/analytics" element={<AnalyticsPage />} />
        <Route path="/whales" element={<WhalesPage />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
      <footer className="page-footer"><span>Signals are informational analysis, not trading instructions.</span><span>Market prices may be indicative or delayed.</span></footer>
    </main>
  </div>;
}
