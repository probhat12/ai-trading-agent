import { useEffect, useRef, useState } from 'react';

export const WATCHLIST_LIMIT = 20;
const STORAGE_KEY = 'signal-desk.instrument-watchlist.v1';

function isCanonicalInstrumentId(value: unknown): value is string {
  return typeof value === 'string' && /^coingecko:[^:/,|\s]+\|[A-Z0-9]+-[A-Z0-9]+$/.test(value);
}

function restore(): { ids: string[]; notice: string | null } {
  let stored: string | null;
  try {
    stored = window.localStorage.getItem(STORAGE_KEY);
  } catch {
    return { ids: [], notice: 'Browser storage is unavailable; watchlist changes will last for this session only.' };
  }
  if (stored === null) return { ids: [], notice: null };
  try {
    const parsed: unknown = JSON.parse(stored);
    if (!Array.isArray(parsed)) return { ids: [], notice: 'Saved watchlist data was invalid and has been reset.' };
    const ids = [...new Set(parsed.filter(isCanonicalInstrumentId))].slice(0, WATCHLIST_LIMIT);
    const hadInvalidValues = parsed.length !== ids.length || parsed.some((id) => !isCanonicalInstrumentId(id));
    return {
      ids,
      notice: hadInvalidValues ? 'Invalid, duplicate, or non pair-specific saved entries were removed from this browser watchlist.' : null,
    };
  } catch {
    return { ids: [], notice: 'Saved watchlist data was malformed and has been reset.' };
  }
}

export function useInstrumentWatchlist() {
  const [restored] = useState(restore);
  const [ids, setIds] = useState(restored.ids);
  const [notice, setNotice] = useState<string | null>(restored.notice);
  const idsRef = useRef(restored.ids);

  useEffect(() => {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(ids));
    } catch {
      setNotice((current) => current ?? 'Browser storage is unavailable; watchlist changes will last for this session only.');
    }
  }, [ids]);

  const add = (instrumentId: string) => {
    const current = idsRef.current;
    if (!isCanonicalInstrumentId(instrumentId) || current.includes(instrumentId)) return false;
    if (current.length >= WATCHLIST_LIMIT) {
      setNotice(`The browser watchlist is limited to ${WATCHLIST_LIMIT} instruments.`);
      return false;
    }
    const next = [...current, instrumentId];
    idsRef.current = next;
    setIds(next);
    return true;
  };

  const remove = (instrumentId: string) => {
    const next = idsRef.current.filter((id) => id !== instrumentId);
    idsRef.current = next;
    setIds(next);
  };

  return { ids, add, remove, notice, limit: WATCHLIST_LIMIT };
}
