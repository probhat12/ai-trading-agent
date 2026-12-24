import { lazy, Suspense, useState } from 'react';
import { NavLink, Navigate, Route, Routes, useLocation } from 'react-router-dom';
import { DashboardPage } from '../pages/DashboardPage';
import { PredictionsPage } from '../pages/PredictionsPage';
import { ScannerPage } from '../pages/ScannerPage';
import { SignalsPage } from '../pages/SignalsPage';
import { SignalDetailPage } from '../pages/SignalDetailPage';
import { AnalyticsPage } from '../pages/AnalyticsPage';
import { WhalesPage } from '../pages/WhalesPage';
import { PerpetualsPage } from '../pages/PerpetualsPage';
import { NewsPage } from '../pages/NewsPage';
import { AdminPage } from '../pages/AdminPage';
import { PublicHomePage } from '../pages/PublicHomePage';
import { PricingPage } from '../pages/PricingPage';
import { RegisterPage } from '../pages/RegisterPage';
import { BillingPage } from '../pages/BillingPage';
import { navigation } from './navigation';
import { AuthProvider, useAuth } from '../auth/AuthContext';
import { LoginPage } from '../auth/LoginPage';
import { BRAND_NAME, BRAND_TAGLINE, BrandLockup, BrandMark } from '../components/Brand';
import { ThemeSelector } from '../components/ThemeSelector';
import { ThemeProvider } from '../theme/ThemeContext';

// The chart page is the only consumer of lightweight-charts, so it is split
// into its own chunk and fetched only when the route is opened.
const ChartsPage = lazy(() => import('../pages/ChartsPage').then((module) => ({ default: module.ChartsPage })));

function Glyph({ name }: { name: string }) {
  const paths: Record<string, string> = {
    grid: 'M4 4h6v6H4z M14 4h6v6h-6z M4 14h6v6H4z M14 14h6v6h-6z',
    pulse: 'M3 12h4l3-7 4 14 3-7h4',
    news: 'M5 4h14v16H5z M8 8h8 M8 12h8 M8 16h5',
    chart: 'M4 19V5 M4 19h17 M8 15l3-4 3 2 5-7',
    candles: 'M7 4v3 M7 17v3 M5 7h4v10H5z M17 3v3 M17 16v5 M15 6h4v10h-4z',
    target: 'M12 3v3 M12 18v3 M3 12h3 M18 12h3 M21 12a9 9 0 1 1-9-9 9 9 0 0 1 9 9z M15.5 12a3.5 3.5 0 1 1-7 0 3.5 3.5 0 0 1 7 0z',
    scan: 'M4 8V4h4 M16 4h4v4 M20 16v4h-4 M8 20H4v-4 M8 8h8v8H8z',
    whale: 'M3 12c0-4 3-7 8-7 4 0 7 2 8 5l2-2v6l-3-1c-1 4-4 7-8 7-4 0-7-3-7-8z M8 10h.01 M14 10h.01 M6 18l-2 2 M17 18l2 2',
    shield: 'M12 3l7 3v5c0 4.5-3 8-7 10-4-2-7-5.5-7-10V6z M9 12l2 2 4-4',
    perps: 'M4 17l5-5 4 3 7-8 M15 7h5v5',
    card: 'M3 6h18v12H3z M3 10h18 M16 14h2',
  };
  return <svg className="nav-icon" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round"><path d={paths[name] ?? paths.grid} /></svg>;
}

function SidebarNav({ mobile = false }: { mobile?: boolean }) {
  const auth = useAuth();
  const items = navigation.filter((item) =>
    (!('adminOnly' in item && item.adminOnly) || auth.user?.role === 'admin')
    && !(mobile && item.to === '/scanner'));
  return <nav className="sidebar-nav" aria-label="Primary navigation">
    {items.map((item) => <NavLink key={item.to} to={item.to} end={item.to === '/'} className={({ isActive }) => `nav-link${isActive ? ' is-active' : ''}`}>
      <Glyph name={item.icon} /><span>{item.label}</span>
    </NavLink>)}
  </nav>;
}

function pageTitle(path: string) {
  const page = navigation.find((item) => item.to === path || (item.to === '/signals' && path.startsWith('/signals/')));
  return page?.label ?? 'Dashboard';
}

export function App() {
  return <ThemeProvider><AuthProvider><AuthenticatedApp /></AuthProvider></ThemeProvider>;
}

function PublicApp() {
  return <div className="app-frame">
    <main className="main-area">
      <header className="topbar">
        <a className="brand" href="/" aria-label={`${BRAND_NAME} home`}><BrandLockup /></a>
        <div className="topbar-right">
          <nav className="public-nav" aria-label="Public navigation">
            <NavLink to="/" end className={({ isActive }) => `nav-link public-nav-link${isActive ? ' is-active' : ''}`}>Market overview</NavLink>
            <NavLink to="/charts" className={({ isActive }) => `nav-link public-nav-link${isActive ? ' is-active' : ''}`}>Charts</NavLink>
            <NavLink to="/pricing" className={({ isActive }) => `nav-link public-nav-link${isActive ? ' is-active' : ''}`}>Pricing</NavLink>
            <NavLink to="/register" className={({ isActive }) => `nav-link public-nav-link${isActive ? ' is-active' : ''}`}>Create account</NavLink>
            <NavLink to="/login" className={({ isActive }) => `nav-link public-nav-link${isActive ? ' is-active' : ''}`}>Sign in</NavLink>
          </nav>
          <ThemeSelector />
        </div>
      </header>
      <Suspense fallback={<p className="page-loading" role="status">Loading charts…</p>}>
        <Routes>
          <Route path="/" element={<PublicHomePage />} />
          <Route path="/charts" element={<ChartsPage />} />
          <Route path="/pricing" element={<PricingPage />} />
          <Route path="/register" element={<RegisterPage />} />
          <Route path="/login" element={<LoginPage />} />
          <Route path="*" element={<LoginPage />} />
        </Routes>
      </Suspense>
      <footer className="page-footer"><span><strong className="footer-brand">{BRAND_NAME}</strong> · {BRAND_TAGLINE}</span><span>Signals are informational analysis, not trading instructions. Market prices may be indicative or delayed.</span></footer>
    </main>
  </div>;
}

function AuthenticatedApp() {
  const location = useLocation();
  const title = pageTitle(location.pathname);
  const auth = useAuth();
  const [logoutError, setLogoutError] = useState<string | null>(null);
  if (auth.checking) return <main className="auth-page"><p role="status">Checking secure session…</p></main>;
  if (auth.unavailable) return <main className="auth-page"><section className="auth-card"><h1>Sign-in service unavailable</h1><p>{auth.unavailable}</p><button className="button" onClick={auth.refresh}>Retry</button></section></main>;
  if (!auth.user) return <PublicApp />;
  return <div className="app-frame">
    <aside className="sidebar">
      <a className="brand" href="/" aria-label={`${BRAND_NAME} home`}>
        <BrandLockup />
      </a>
      <div className="workspace-label">WORKSPACE</div>
      <SidebarNav />
      <div className="sidebar-bottom">
        <div className="analysis-note"><span className="note-icon">◈</span><div><strong>Analysis only</strong><small>No trading or account access</small></div></div>
        <span className="sidebar-version">{BRAND_NAME} <span>·</span> 0.1</span>
      </div>
    </aside>
    <main className="main-area">
      <header className="topbar">
        <div className="mobile-brand"><BrandMark /><strong>BANKRUPT <em>AI</em></strong></div>
        <div className="breadcrumb"><span>Workspace</span><span className="breadcrumb-sep">/</span><strong>{title}</strong></div>
        <div className="topbar-right"><ThemeSelector /><span className="local-badge"><span className="status-dot" />{auth.user.username}</span><span className="analysis-badge">READ ONLY</span><button className="button button-subtle auth-logout" onClick={() => { setLogoutError(null); void auth.logout().catch((error: unknown) => setLogoutError(error instanceof Error ? error.message : 'Sign-out failed.')); }}>Sign out</button></div>
      </header>
      <div className="mobile-nav"><SidebarNav mobile /></div>
      {logoutError && <p className="auth-inline-error" role="alert">{logoutError}</p>}
      <Suspense fallback={<p className="page-loading" role="status">Loading charts…</p>}>
      <Routes>
        <Route path="/" element={<DashboardPage />} />
        <Route path="/charts" element={<ChartsPage />} />
        <Route path="/predictions" element={<PredictionsPage />} />
        <Route path="/scanner" element={<ScannerPage />} />
        <Route path="/signals" element={<SignalsPage />} />
        <Route path="/signals/:signalId" element={<SignalDetailPage />} />
        <Route path="/news" element={<NewsPage />} />
        <Route path="/analytics" element={<AnalyticsPage />} />
        <Route path="/billing" element={<BillingPage />} />
        <Route path="/pricing" element={<PricingPage />} />
        <Route path="/whales" element={<WhalesPage />} />
        <Route path="/perpetuals" element={<PerpetualsPage />} />
        <Route path="/admin" element={<AdminPage />} />
        <Route path="/login" element={<Navigate to="/" replace />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
      </Suspense>
      <footer className="page-footer"><span><strong className="footer-brand">{BRAND_NAME}</strong> · {BRAND_TAGLINE}</span><span>Signals are informational analysis, not trading instructions. Market prices may be indicative or delayed.</span></footer>
    </main>
  </div>;
}
