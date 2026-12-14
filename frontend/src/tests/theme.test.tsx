import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ThemeProvider, THEME_STORAGE_KEY } from '../theme/ThemeContext';
import { ThemeSelector } from '../components/ThemeSelector';

const localValues = new Map<string, string>();
const localStore = {
  get length() { return localValues.size; },
  clear: () => localValues.clear(),
  getItem: (key: string) => localValues.get(key) ?? null,
  key: (index: number) => [...localValues.keys()][index] ?? null,
  removeItem: (key: string) => { localValues.delete(key); },
  setItem: (key: string, value: string) => { localValues.set(key, String(value)); },
} as Storage;

function installMatchMedia(initialDark: boolean) {
  const listeners = new Set<(event: MediaQueryListEvent) => void>();
  const query = {
    media: '(prefers-color-scheme: dark)',
    matches: initialDark,
    onchange: null,
    addEventListener: (_type: string, listener: (event: MediaQueryListEvent) => void) => listeners.add(listener),
    removeEventListener: (_type: string, listener: (event: MediaQueryListEvent) => void) => listeners.delete(listener),
    addListener: (listener: (event: MediaQueryListEvent) => void) => listeners.add(listener),
    removeListener: (listener: (event: MediaQueryListEvent) => void) => listeners.delete(listener),
    dispatchEvent: () => true,
  };
  Object.defineProperty(window, 'matchMedia', { configurable: true, value: vi.fn(() => query) });
  return {
    setDark(dark: boolean) {
      query.matches = dark;
      for (const listener of listeners) listener({ matches: dark } as MediaQueryListEvent);
    },
  };
}

function renderTheme() {
  return render(<ThemeProvider><ThemeSelector /></ThemeProvider>);
}

beforeEach(() => {
  localValues.clear();
  Object.defineProperty(window, 'localStorage', { configurable: true, value: localStore });
  document.documentElement.removeAttribute('data-theme');
});
afterEach(() => { cleanup(); localValues.clear(); vi.restoreAllMocks(); });

describe('adaptive theme', () => {
  it('follows a light device preference in system mode', () => {
    installMatchMedia(false);
    renderTheme();
    expect(document.documentElement.dataset.theme).toBe('light');
    expect(screen.getByRole('button', { name: 'System theme' })).toHaveAttribute('aria-pressed', 'true');
  });

  it('follows a dark device preference in system mode', () => {
    installMatchMedia(true);
    renderTheme();
    expect(document.documentElement.dataset.theme).toBe('dark');
  });

  it('updates automatically when the device appearance changes', async () => {
    const media = installMatchMedia(false);
    renderTheme();
    expect(document.documentElement.dataset.theme).toBe('light');
    media.setDark(true);
    await waitFor(() => expect(document.documentElement.dataset.theme).toBe('dark'));
  });

  it('applies a manual light selection and persists it', async () => {
    installMatchMedia(true);
    renderTheme();
    fireEvent.click(screen.getByRole('button', { name: 'Light theme' }));
    await waitFor(() => expect(document.documentElement.dataset.theme).toBe('light'));
    expect(localStorage.getItem(THEME_STORAGE_KEY)).toBe('light');
    expect(screen.getByRole('button', { name: 'Light theme' })).toHaveAttribute('aria-pressed', 'true');
  });

  it('applies a manual dark selection and persists it', async () => {
    installMatchMedia(false);
    renderTheme();
    fireEvent.click(screen.getByRole('button', { name: 'Dark theme' }));
    await waitFor(() => expect(document.documentElement.dataset.theme).toBe('dark'));
    expect(localStorage.getItem(THEME_STORAGE_KEY)).toBe('dark');
  });

  it('restores a saved preference after a refresh', () => {
    installMatchMedia(false);
    localValues.set(THEME_STORAGE_KEY, 'dark');
    renderTheme();
    expect(document.documentElement.dataset.theme).toBe('dark');
    expect(screen.getByRole('button', { name: 'Dark theme' })).toHaveAttribute('aria-pressed', 'true');
  });
});
