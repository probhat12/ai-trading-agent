import { useState, type FormEvent } from 'react';
import { useAdminAuth } from '../AdminContext';

export function AdminLogin() {
  const auth = useAdminAuth();
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setError(null);
    setPending(true);
    try {
      await auth.login(username.trim(), password);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Administrator sign-in failed.');
    } finally {
      setPending(false);
    }
  }

  return <main className="admin-auth-shell">
    <section className="panel admin-auth-card" aria-labelledby="admin-login-title">
      <span className="eyebrow">BANKRUPT AI · ADMINISTRATION</span>
      <h1 id="admin-login-title">Administrator sign in</h1>
      <p className="page-note">This control panel is separate from the main site. Only administrator accounts can sign in here.</p>
      <form className="admin-form" onSubmit={(event) => void submit(event)}>
        <label>Username
          <input value={username} onChange={(event) => setUsername(event.target.value)}
            required minLength={1} maxLength={64} autoComplete="username" />
        </label>
        <label>Password
          <input type="password" value={password} onChange={(event) => setPassword(event.target.value)}
            required minLength={1} maxLength={256} autoComplete="current-password" />
        </label>
        {error && <p className="filter-validation" role="alert">{error}</p>}
        <button className="button button-primary" type="submit" disabled={pending}>
          {pending ? 'Signing in…' : 'Sign in'}
        </button>
      </form>
    </section>
  </main>;
}
