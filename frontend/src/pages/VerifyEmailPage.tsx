import { useEffect, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { api } from '../api/client';

type VerifyState = { status: 'working' } | { status: 'done'; email: string | null } |
  { status: 'error'; message: string };

export function VerifyEmailPage() {
  const [params] = useSearchParams();
  const token = params.get('token') ?? '';
  const [state, setState] = useState<VerifyState>({ status: 'working' });

  useEffect(() => {
    let active = true;
    if (!token) {
      setState({ status: 'error', message: 'The verification link has no token.' });
      return;
    }
    void api.authVerifyEmail(token).then((result) => {
      if (active) setState({ status: 'done', email: result.email });
    }).catch((reason: unknown) => {
      if (active) setState({ status: 'error', message: reason instanceof Error ? reason.message : 'Email verification failed.' });
    });
    return () => { active = false; };
  }, [token]);

  return <div className="auth-page">
    <section className="auth-card" aria-labelledby="verify-heading">
      <span className="eyebrow">EMAIL VERIFICATION</span>
      <h1 id="verify-heading">Verify your email</h1>
      {state.status === 'working' && <p role="status">Checking your verification link…</p>}
      {state.status === 'done' && <>
        <p role="status">Email verified{state.email ? `: ${state.email}` : ''}. Your 30-day trial is active.</p>
        <p><Link className="button" to="/billing">Go to billing</Link></p>
      </>}
      {state.status === 'error' && <>
        <p className="auth-error" role="alert">{state.message}</p>
        <p>Sign in and request a new link from the billing page.</p>
        <p><Link className="button button-subtle" to="/login">Sign in</Link></p>
      </>}
    </section>
  </div>;
}
