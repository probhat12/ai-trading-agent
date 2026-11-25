import { useEffect, useRef, useState } from 'react';
import { ApiError, api } from '../api/client';
import type { Instrument } from '../api/contracts';

type Verification = {
  status: 'checking' | 'supported' | 'ambiguous' | 'unsupported' | 'error';
  selectedPair?: string;
  instrument?: Instrument;
  listings?: Instrument[];
  message?: string;
};

function coinId(instrumentId: string) {
  return instrumentId.startsWith('coingecko:') ? instrumentId.slice('coingecko:'.length).split('|')[0] : '';
}

function pairId(id: string, pair: string) { return `${id}|${pair.replace('/', '-')}`; }

function verifiedSpot(instrument: Instrument) {
  return instrument.instrument_id.startsWith('coingecko:') && instrument.availability === 'supported' &&
    instrument.provider === 'binance_spot' && instrument.market_data_available && Boolean(instrument.provider_symbol);
}

export function InstrumentSearch({
  watchedIds,
  onAdd,
}: {
  watchedIds: string[];
  onAdd: (instrumentId: string) => boolean;
}) {
  const [query, setQuery] = useState('');
  const [results, setResults] = useState<Instrument[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [verification, setVerification] = useState<Record<string, Verification>>({});
  const [notice, setNotice] = useState<string | null>(null);
  const [retrySearch, setRetrySearch] = useState(0);
  const version = useRef(0);
  const normalizedQuery = query.trim();

  useEffect(() => {
    const requestVersion = ++version.current;
    setVerification({});
    setNotice(null);
    if (!normalizedQuery) {
      setResults(null);
      setSearching(false);
      setSearchError(null);
      return;
    }
    const controller = new AbortController();
    setResults(null);
    setSearching(true);
    setSearchError(null);
    const timer = window.setTimeout(() => {
      void api.cryptoSearch(normalizedQuery, { signal: controller.signal }).then((items) => {
        if (requestVersion === version.current && !controller.signal.aborted) setResults(items);
      }).catch((error: unknown) => {
        if (requestVersion === version.current && !controller.signal.aborted && !(error instanceof ApiError && error.kind === 'aborted')) {
          setSearchError(error instanceof Error ? error.message : 'Instrument search is unavailable.');
        }
      }).finally(() => {
        if (requestVersion === version.current && !controller.signal.aborted) setSearching(false);
      });
    }, 300);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [normalizedQuery, retrySearch]);

  const verify = async (instrument: Instrument) => {
    const id = instrument.instrument_id;
    const idPart = coinId(id);
    if (!idPart || verification[id]?.status === 'checking') return;
    const requestVersion = version.current;
    setNotice(null);
    setVerification((current) => ({ ...current, [id]: { status: 'checking' } }));
    try {
      const resolution = await api.cryptoResolution(idPart);
      if (requestVersion !== version.current) return;
      if (resolution.instrument_id === id && verifiedSpot(resolution)) {
        setVerification((current) => ({ ...current, [id]: { status: 'supported', instrument: resolution, selectedPair: resolution.provider_symbol ?? undefined } }));
        return;
      }
      if (resolution.availability === 'discoverable') {
        const listings = await api.cryptoListings(idPart);
        if (requestVersion !== version.current) return;
        setVerification((current) => ({
          ...current,
          [id]: { status: 'ambiguous', instrument: resolution, listings },
        }));
        return;
      }
      setVerification((current) => ({
        ...current,
        [id]: { status: 'unsupported', instrument: resolution, message: resolution.availability_reason ?? 'No verified Binance Spot listing is available.' },
      }));
    } catch (error) {
      if (requestVersion !== version.current) return;
      setVerification((current) => ({
        ...current,
        [id]: { status: 'error', message: error instanceof Error ? error.message : 'Binance Spot support could not be verified.' },
      }));
    }
  };

  const add = (instrumentId: string) => {
    if (onAdd(instrumentId)) setNotice('Added to this browser’s watchlist.');
    else setNotice(watchedIds.includes(instrumentId) ? 'This instrument is already on the watchlist.' : 'The watchlist is full or this ID is invalid.');
  };

  return <section className="instrument-search" aria-label="Instrument search">
    <label htmlFor="instrument-search-input">Search crypto instruments</label>
    <input id="instrument-search-input" type="search" value={query} onChange={(event) => setQuery(event.target.value)}
      placeholder="Search by name or symbol" autoComplete="off" />
    {notice && <p className="watchlist-notice" role="status">{notice}</p>}
    {searching && <p className="instrument-search-state" role="status">Searching instruments…</p>}
    {searchError && <div className="instrument-search-error" role="alert"><span>{searchError}</span><button className="button button-subtle" onClick={() => setRetrySearch((value) => value + 1)}>Retry search</button></div>}
    {!normalizedQuery && <p className="instrument-search-state">Search results are discovery references. Verify Binance Spot support before adding a quote.</p>}
    {results?.length === 0 && <p className="instrument-search-state">No crypto instruments matched this search.</p>}
    {!!results?.length && <ul className="instrument-search-results">
      {results.map((instrument) => {
        const checked = verification[instrument.instrument_id];
        const verifiedPairId = checked?.status === 'supported' ? pairId(instrument.instrument_id, checked.selectedPair ?? checked.instrument?.provider_symbol ?? '') : null;
        const alreadyWatched = verifiedPairId ? watchedIds.includes(verifiedPairId) : false;
        const statusText = checked?.status === 'supported' ? `Binance Spot supported · ${checked.instrument?.provider_symbol}`
          : checked?.status === 'ambiguous' ? 'Ambiguous Binance Spot listings'
            : checked?.status === 'unsupported' ? 'Binance Spot unsupported'
              : checked?.status === 'checking' ? 'Checking Binance Spot…'
                : checked?.status === 'error' ? 'Verification unavailable'
                  : 'Discoverable · not yet verified';
        return <li className="instrument-search-result" key={instrument.instrument_id}>
          <div className="instrument-search-identity">
            <strong>{instrument.name} <span>{instrument.symbol}</span></strong>
            <code>{instrument.instrument_id}</code>
            <span className={`instrument-availability availability-${checked?.status ?? 'discoverable'}`}>{statusText}</span>
            {checked?.message && <small>{checked.message}</small>}
            {checked?.status === 'ambiguous' && <><small>{checked.listings?.length ? 'Choose an exact pair verified by Binance Spot:' : 'Listings could not be loaded; no pair can be added.'}</small>{checked.listings?.map((listing) => { const pair = listing.provider_symbol ?? ''; const selectedId = pairId(instrument.instrument_id, pair); const pairWatched = watchedIds.includes(selectedId); return <button key={pair} className="button button-subtle pair-choice" disabled={pairWatched || !pair} onClick={() => add(selectedId)}>{pair} · {pairWatched ? 'On watchlist' : 'Verify and add pair'}</button>; })}</>}
          </div>
          {checked?.status === 'supported'
            ? <button className="button" disabled={alreadyWatched} onClick={() => add(pairId(instrument.instrument_id, checked.selectedPair ?? checked.instrument?.provider_symbol ?? ''))}>{alreadyWatched ? 'On watchlist' : `Add ${checked.selectedPair} to watchlist`}</button>
            : <button className="button" disabled={checked?.status === 'checking'} onClick={() => void verify(instrument)}>{checked?.status === 'error' ? 'Retry verification' : checked?.status === 'ambiguous' || checked?.status === 'unsupported' ? 'Check again' : 'Verify Binance Spot'}</button>}
        </li>;
      })}
    </ul>}
  </section>;
}
