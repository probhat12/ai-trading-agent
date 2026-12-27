import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import { AdminApiError, adminApi } from './client';
import type { AdminPermission, AdminUser } from './types';

interface AdminAuthState {
  user: AdminUser | null;
  csrfToken: string | null;
  permissions: AdminPermission[];
  checking: boolean;
  login: (username: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
  has: (permission: AdminPermission) => boolean;
}

const AdminAuthContext = createContext<AdminAuthState | null>(null);

/**
 * Separate administrator session state. It reads `/admin/auth/session` and
 * never uses the main-site AuthContext, so the admin frontend stays isolated.
 */
export function AdminAuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AdminUser | null>(null);
  const [csrfToken, setCsrfToken] = useState<string | null>(null);
  const [permissions, setPermissions] = useState<AdminPermission[]>([]);
  const [checking, setChecking] = useState(true);

  useEffect(() => {
    let active = true;
    void adminApi.session().then((session) => {
      if (!active) return;
      setUser(session.user);
      setCsrfToken(session.csrf_token);
      setPermissions(session.permissions);
    }).catch(() => {
      if (!active) return;
      setUser(null);
      setCsrfToken(null);
      setPermissions([]);
    }).finally(() => { if (active) setChecking(false); });
    return () => { active = false; };
  }, []);

  const login = useCallback(async (username: string, password: string) => {
    const session = await adminApi.login(username, password);
    if (!session.user || !session.csrf_token) throw new AdminApiError('Administrator access is required.');
    setUser(session.user);
    setCsrfToken(session.csrf_token);
    setPermissions(session.permissions);
  }, []);

  const logout = useCallback(async () => {
    if (csrfToken) {
      try {
        await adminApi.logout(csrfToken);
      } catch (error) {
        if (!(error instanceof AdminApiError) || error.status !== 401) throw error;
      }
    }
    setUser(null);
    setCsrfToken(null);
    setPermissions([]);
  }, [csrfToken]);

  const has = useCallback((permission: AdminPermission) => permissions.includes(permission), [permissions]);

  const value = useMemo(() => ({ user, csrfToken, permissions, checking, login, logout, has }),
    [user, csrfToken, permissions, checking, login, logout, has]);
  return <AdminAuthContext.Provider value={value}>{children}</AdminAuthContext.Provider>;
}

export function useAdminAuth() {
  const value = useContext(AdminAuthContext);
  if (!value) throw new Error('useAdminAuth must be used within AdminAuthProvider.');
  return value;
}
