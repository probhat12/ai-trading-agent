import type { ReactNode } from 'react';
import { useTheme, type ThemeMode } from '../theme/ThemeContext';

const OPTIONS: { mode: ThemeMode; label: string; icon: ReactNode }[] = [
  {
    mode: 'system',
    label: 'System theme',
    icon: <svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><rect x="3" y="4" width="18" height="13" rx="2" /><path d="M9 21h6M12 17v4" /></svg>,
  },
  {
    mode: 'light',
    label: 'Light theme',
    icon: <svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="4" /><path d="M12 2v2M12 20v2M2 12h2M20 12h2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M19.1 4.9l-1.4 1.4M6.3 17.7l-1.4 1.4" /></svg>,
  },
  {
    mode: 'dark',
    label: 'Dark theme',
    icon: <svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d="M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5Z" /></svg>,
  },
];

export function ThemeSelector() {
  const { mode, setMode } = useTheme();
  return <div className="theme-switch" role="group" aria-label="Colour theme">
    {OPTIONS.map((option) => <button
      key={option.mode}
      type="button"
      className={`theme-option${mode === option.mode ? ' is-active' : ''}`}
      aria-pressed={mode === option.mode}
      aria-label={option.label}
      title={option.label}
      onClick={() => setMode(option.mode)}
    >
      {option.icon}
      <span className="theme-option-label">{option.label.replace(' theme', '')}</span>
    </button>)}
  </div>;
}
