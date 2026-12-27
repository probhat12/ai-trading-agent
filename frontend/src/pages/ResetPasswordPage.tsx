import { useState, type FormEvent } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { api } from '../api/client';

export function ResetPasswordPage() {
  const [params] = useSearchParams();
  const token = params.get('token') ?? '';
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (pending) return;
    if (!token) { setError('The reset link has no token.'); return; }
    if (password !== confirm) { setError('The two passwords do not match.'); return; }
    setPending(true);
    setError(null);
    try {
      const result = await api.authResetPassword(token, password);
      setMessage(result.message);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'The password could not be reset. Request a new link.');
    } finally {
      setPending(false);
      setPassword('');
      setConfirm('');
    }
  };

  return <div className="auth-page">
    <section className="auth-card" aria-labelledby="reset-heading">
      <span className="eyebrow">PASSWORD RECOVERY</span>
      <h1 id="reset-heading">Set a new password</h1>
      {message ? <>
        <p role="status">{message}</p>
        <p><a className="button" href="/login">Sign in</a></p>
      </> : <form onSubmit={(event) => void submit(event)}>
        <p>Use at least 12 characters. All old sessions sign out after the reset.</p>
        <label htmlFor="reset-password">New password</label>
        <input id="reset-password" type="password" autoComplete="new-password" required minLength={12} maxLength={72}
          value={password} onChange={(event) => setPassword(event.target.value)} />
        <label htmlFor="reset-confirm">Confirm new password</label>
        <input id="reset-confirm" type="password" autoComplete="new-password" required minLength={12} maxLength={72}
          value={confirm} onChange={(event) => setConfirm(event.target.value)} />
        {error && <p className="auth-error" role="alert">{error}</p>}
        <button className="button auth-submit" type="submit" disabled={pending || !token}>
          {pending ? 'Resetting…' : 'Reset password'}
        </button>
      </form>}
      <small><Link to="/forgot-password">Request a new link</Link> · <Link to="/login">Back to sign in</Link></small>
    </section>
  </div>;
}
