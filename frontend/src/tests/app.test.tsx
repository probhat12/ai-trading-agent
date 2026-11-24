import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App } from '../app/App';
import { api } from '../api/client';

vi.mock('../api/client', () => ({
  api: {
    instruments: vi.fn(), cryptoTop: vi.fn(), latestSignals: vi.fn(), signals: vi.fn(), signalDetail: vi.fn(), marketStatus: vi.fn(), newsStatus: vi.fn(),
  },
  ApiError: class ApiError extends Error { constructor(message: string) { super(message); } },
}));

const mocks = vi.mocked(api);
function renderAt(path = '/') {
  return render(<MemoryRouter initialEntries={[path]}><App /></MemoryRouter>);
}

afterEach(() => vi.clearAllMocks());

describe('dashboard foundation routes and states', () => {
  it('navigates to the dashboard and placeholder routes from primary navigation', async () => {
    mocks.instruments.mockResolvedValue([]);
    mocks.cryptoTop.mockResolvedValue([]);
    mocks.latestSignals.mockResolvedValue({ items: [], limit: 5, offset: 0, total: 0 });
    mocks.signals.mockResolvedValue({ items: [], limit: 25, offset: 0, total: 0 });
    mocks.marketStatus.mockResolvedValue({ items: [] });
    mocks.newsStatus.mockResolvedValue({ provider: 'gdelt_doc2', enabled: false, availability: 'disabled', last_attempt_at: null, last_success_at: null, cached_item_count: 0, result_age_seconds: null, last_error_type: null, next_request_at: null });
    renderAt();
    fireEvent.click(screen.getAllByRole('link', { name: 'Signals' })[0]!);
    expect(await screen.findByRole('heading', { name: 'Signals' })).toBeInTheDocument();
    expect(await screen.findByText('No signals match these filters')).toBeInTheDocument();
    fireEvent.click(screen.getAllByRole('link', { name: 'News' })[0]!);
    expect(await screen.findByRole('heading', { name: 'News intelligence' })).toBeInTheDocument();
    fireEvent.click(screen.getAllByRole('link', { name: 'Analytics' })[0]!);
    expect(await screen.findByRole('heading', { name: 'Signal analytics' })).toBeInTheDocument();
  });

  it('shows loading and then an empty signal state', async () => {
    mocks.instruments.mockResolvedValue([]);
    mocks.cryptoTop.mockResolvedValue([]);
    mocks.latestSignals.mockResolvedValue({ items: [], limit: 5, offset: 0, total: 0 });
    mocks.signals.mockResolvedValue({ items: [], limit: 25, offset: 0, total: 0 });
    mocks.marketStatus.mockResolvedValue({ items: [] });
    mocks.newsStatus.mockResolvedValue({ provider: 'gdelt_doc2', enabled: false, availability: 'disabled', last_attempt_at: null, last_success_at: null, cached_item_count: 0, result_age_seconds: null, last_error_type: null, next_request_at: null });
    renderAt();
    expect(screen.getByText('Connecting to market services')).toBeInTheDocument();
    expect(await screen.findByText('No signals recorded yet')).toBeInTheDocument();
  });

  it('renders service errors and offers a retry', async () => {
    mocks.instruments.mockRejectedValue(new Error('offline'));
    mocks.cryptoTop.mockRejectedValue(new Error('offline'));
    mocks.latestSignals.mockRejectedValue(new Error('offline'));
    mocks.marketStatus.mockRejectedValue(new Error('offline'));
    mocks.newsStatus.mockRejectedValue(new Error('offline'));
    renderAt();
    expect(await screen.findByText('Dashboard is offline')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
  });
});
