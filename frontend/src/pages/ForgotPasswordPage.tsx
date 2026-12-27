import { useState, type FormEvent } from 'react';
import { Link } from 'react-router-dom';
import { api } from '../api/client';

export function ForgotPasswordPage() {
  const [email, setEmail] = useState('');
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (pending) return;
    setPending(true);
    setError(null);
    try {
      const result = await api.authForgotPassword(email.trim());
      setMessage(result.message);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'The reset request could not be sent. Try again.');
    } finally {
      setPending(false);
    }
  };

  return <div className="auth-page">
    <section className="auth-card" aria-labelledby="forgot-heading">
      <span className="eyebrow">PASSWORD RECOVERY</span>
      <h1 id="forgot-heading">Forgot your password?</h1>
      <p>Enter the email address on your account. If it matches an account, we send a reset link that is valid for one hour.</p>
      {message ? <p role="status">{message}</p> : <form onSubmit={(event) => void submit(event)}>
        <label htmlFor="forgot-email">Email</label>
        <input id="forgot-email" type="email" autoComplete="email" required maxLength={254}
          value={email} onChange={(event) => setEmail(event.target.value)} />
        {error && <p className="auth-error" role="alert">{error}</p>}
        <button className="button auth-submit" type="submit" disabled={pending}>
          {pending ? 'Sending…' : 'Send reset link'}
        </button>
      </form>}
      <small><Link to="/login">Back to sign in</Link></small>
    </section>
  </div>;
}
