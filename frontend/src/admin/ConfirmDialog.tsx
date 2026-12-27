export interface ConfirmDetail {
  label: string;
  value: string;
}

export interface ConfirmRequest {
  title: string;
  confirmLabel: string;
  details: ConfirmDetail[];
  run: () => Promise<void>;
}

/** Confirmation dialog for irreversible or financially sensitive actions. */
export function ConfirmDialog({ request, busy, onCancel, onConfirm }: {
  request: ConfirmRequest | null;
  busy: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  if (!request) return null;
  return <div className="admin-modal-backdrop">
    <div className="admin-modal" role="dialog" aria-modal="true"
      aria-labelledby="admin-confirm-title">
      <h2 id="admin-confirm-title">{request.title}</h2>
      <dl className="admin-confirm-details">
        {request.details.map((item) => <div key={item.label}>
          <dt>{item.label}</dt>
          <dd>{item.value}</dd>
        </div>)}
      </dl>
      <p className="admin-hint">Check these details before you continue.</p>
      <div className="admin-modal-actions">
        <button type="button" className="button button-subtle"
          onClick={onCancel} disabled={busy}>Cancel</button>
        <button type="button" className="button"
          onClick={onConfirm} disabled={busy}>
          {busy ? 'Working…' : request.confirmLabel}
        </button>
      </div>
    </div>
  </div>;
}
