import { LoaderCircle } from "lucide-react";

/** Spinner plus card-shaped placeholders that match the real result layout. */
export default function LoadingState() {
  return (
    <div className="loading-state" role="status" aria-live="polite">
      <div className="loading-state-inline">
        <LoaderCircle className="loading-state-icon" />
        <p className="loading-state-text">Sedang mencari dokumen yang relevan...</p>
      </div>

      <div className="skeleton-list" aria-hidden="true">
        {[0, 1, 2].map((item) => (
          <div className="skeleton-card" key={item}>
            <div className="skeleton-card-header">
              <span className="skeleton-line skeleton-line-label" />
              <span className="skeleton-line skeleton-line-pill" />
            </div>
            <span className="skeleton-line skeleton-line-title" />
            <span className="skeleton-line skeleton-line-meta" />
            <div className="skeleton-card-body">
              <span className="skeleton-line" />
              <span className="skeleton-line" />
              <span className="skeleton-line skeleton-line-short" />
            </div>
            <div className="skeleton-card-footer">
              <span className="skeleton-line skeleton-line-action" />
              <span className="skeleton-line skeleton-line-action" />
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
