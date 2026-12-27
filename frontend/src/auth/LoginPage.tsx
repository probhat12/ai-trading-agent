import { useState, type FormEvent } from 'react';
import { Link } from 'react-router-dom';
import { ApiError } from '../api/client';
import { BRAND_NAME, BRAND_TAGLINE, BrandLockup } from '../components/Brand';
import { useAuth } from './AuthContext';

export function LoginPage() {
  const { login } = useAuth();
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (pending) return;
    setPending(true);
    setError(null);
    try { await login(username, password); }
    catch (reason) {
      if (reason instanceof ApiError && reason.status === 401) setError('Username or password was not accepted.');
      else if (reason instanceof ApiError && reason.status === 429) setError('Too many sign-in attempts. Wait before trying again.');
      else setError(reason instanceof Error ? reason.message : 'Sign-in failed. Try again.');
    } finally { setPending(false); setPassword(''); }
  };

  return <div className="auth-page">
    <section className="auth-card" aria-labelledby="login-heading">
      <div className="auth-brand"><BrandLockup /></div>
      <span className="eyebrow">PRIVATE WORKSPACE</span>
      <h1 id="login-heading">Sign in to {BRAND_NAME}</h1>
      <p className="auth-tagline">{BRAND_TAGLINE}</p>
      <p>Use your {BRAND_NAME} account. New visitors can create an account with a 30-day trial.</p>
      <form onSubmit={(event) => void submit(event)}>
        <label htmlFor="login-username">Username</label>
        <input id="login-username" autoComplete="username" required maxLength={64}
          value={username} onChange={(event) => setUsername(event.target.value)} />
        <label htmlFor="login-password">Password</label>
        <input id="login-password" type="password" autoComplete="current-password" required maxLength={72}
          value={password} onChange={(event) => setPassword(event.target.value)} />
        <small><Link to="/forgot-password">Forgot password?</Link></small>
        {error && <p className="auth-error" role="alert">{error}</p>}
        <button className="button auth-submit" type="submit" disabled={pending}>
          {pending ? 'Signing in…' : 'Sign in'}
        </button>
      </form>
      <small>No account? <Link to="/register">Create one</Link> · <Link to="/pricing">See plans</Link></small>
      <small>{BRAND_NAME} · analysis workspace only · no account or order access</small>
    </section>
  </div>;
}
