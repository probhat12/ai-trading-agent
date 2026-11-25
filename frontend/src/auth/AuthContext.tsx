import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import { ApiError, api } from '../api/client';
import type { AuthUser } from '../api/contracts';

interface AuthState {
  user: AuthUser | null;
  csrfToken: string | null;
  checking: boolean;
  unavailable: string | null;
  refresh: () => void;
  login: (username: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null);
  const [csrfToken, setCsrfToken] = useState<string | null>(null);
  const [checking, setChecking] = useState(true);
  const [unavailable, setUnavailable] = useState<string | null>(null);
  const [version, setVersion] = useState(0);

  useEffect(() => {
    let active = true;
    void api.authSession().then((session) => {
      if (!active) return;
      setUser(session.user);
      setCsrfToken(session.csrf_token);
      setUnavailable(null);
    }).catch((error: unknown) => {
      if (!active) return;
      setUnavailable(error instanceof Error ? error.message : 'The authentication service is unavailable.');
    }).finally(() => { if (active) setChecking(false); });
    const expire = () => { setUser(null); setCsrfToken(null); setUnavailable(null); };
    window.addEventListener('auth:expired', expire);
    return () => { active = false; window.removeEventListener('auth:expired', expire); };
  }, [version]);

  const refresh = useCallback(() => { setChecking(true); setVersion((value) => value + 1); }, []);
  const login = useCallback(async (username: string, password: string) => {
    const session = await api.authLogin(username, password);
    setUser(session.user);
    setCsrfToken(session.csrf_token);
    setUnavailable(null);
  }, []);
  const logout = useCallback(async () => {
    if (!csrfToken) { setUser(null); return; }
    try { await api.authLogout(csrfToken); }
    catch (error) {
      if (error instanceof ApiError && error.status === 401) { setUser(null); setCsrfToken(null); return; }
      throw error;
    }
    setUser(null);
    setCsrfToken(null);
  }, [csrfToken]);

  const value = useMemo(() => ({ user, csrfToken, checking, unavailable, refresh, login, logout }),
    [user, csrfToken, checking, unavailable, refresh, login, logout]);
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth() {
  const value = useContext(AuthContext);
  if (!value) throw new Error('useAuth must be used within AuthProvider.');
  return value;
}
