import { AlertCircle, RefreshCw } from "lucide-react";
import { useEffect, useState } from "react";

interface ErrorNoticeProps {
  message: string;
  status?: number;
  retryAfterSeconds?: number;
  onRetry: () => void;
}

/** Inline failure surface for a search request, with a 429 cooldown. */
export default function ErrorNotice({
  message,
  status,
  retryAfterSeconds,
  onRetry,
}: ErrorNoticeProps) {
  // Remounted by SearchPage when the error changes, so the prop seeds state.
  const [remaining, setRemaining] = useState(retryAfterSeconds ?? 0);

  useEffect(() => {
    if (remaining <= 0) return;
    const timer = window.setTimeout(() => setRemaining((value) => value - 1), 1000);
    return () => window.clearTimeout(timer);
  }, [remaining]);

  return (
    <div className="error-notice" role="alert">
      <div className="error-notice-header">
        <AlertCircle />
        <h3 className="error-notice-title">Pencarian gagal</h3>
        {status === 429 && <span className="error-notice-badge">429</span>}
      </div>

      <p className="error-notice-message">{message}</p>

      <div className="error-notice-actions">
        <button
          type="button"
          className="error-notice-retry"
          onClick={onRetry}
          disabled={remaining > 0}
        >
          <RefreshCw />
          {remaining > 0 ? `Coba lagi dalam ${remaining}s` : "Coba lagi"}
        </button>
      </div>
    </div>
  );
}
