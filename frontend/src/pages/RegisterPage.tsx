import { useState, type FormEvent } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { ApiError } from '../api/client';
import { useAuth } from '../auth/AuthContext';
import { BRAND_NAME, BRAND_TAGLINE, BrandLockup } from '../components/Brand';

export function RegisterPage() {
  const { register } = useAuth();
  const [params] = useSearchParams();
  const [username, setUsername] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [referral, setReferral] = useState(params.get('ref') ?? '');
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (pending) return;
    setPending(true);
    setError(null);
    try {
      await register(username, password, email, referral);
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 409) setError('That username is already taken.');
      else if (reason instanceof ApiError && reason.status === 422) setError('Check the username, email, password length and referral code.');
      else setError(reason instanceof Error ? reason.message : 'Registration failed. Try again.');
    } finally {
      setPending(false);
      setPassword('');
    }
  };

  return <div className="auth-page">
    <section className="auth-card" aria-labelledby="register-heading">
      <div className="auth-brand"><BrandLockup /></div>
      <span className="eyebrow">CREATE ACCOUNT</span>
      <h1 id="register-heading">Start your free trial</h1>
      <p className="auth-tagline">{BRAND_TAGLINE}</p>
      <p>New accounts get a 30-day premium trial after the email address is verified. Public market data stays free without an account.</p>
      <form onSubmit={(event) => void submit(event)}>
        <label htmlFor="register-username">Username</label>
        <input id="register-username" autoComplete="username" required minLength={3} maxLength={64}
          value={username} onChange={(event) => setUsername(event.target.value)} />
        <label htmlFor="register-email">Email</label>
        <input id="register-email" type="email" autoComplete="email" required maxLength={254}
          value={email} onChange={(event) => setEmail(event.target.value)} />
        <label htmlFor="register-password">Password</label>
        <input id="register-password" type="password" autoComplete="new-password" required minLength={12} maxLength={72}
          value={password} onChange={(event) => setPassword(event.target.value)} />
        <label htmlFor="register-referral">Referral code (optional)</label>
        <input id="register-referral" maxLength={32} value={referral}
          onChange={(event) => setReferral(event.target.value.toUpperCase())} />
        <p className="page-note">A verification link is sent to this email. Verify it to unlock the 30-day trial.</p>
        {error && <p className="auth-error" role="alert">{error}</p>}
        <button className="button auth-submit" type="submit" disabled={pending}>
          {pending ? 'Creating account…' : 'Create account'}
        </button>
      </form>
      <small>Already have an account? <Link to="/login">Sign in</Link>. See <Link to="/pricing">plans</Link>.</small>
      <small>{BRAND_NAME} · sandbox payments only · no real charge is taken</small>
    </section>
  </div>;
}
