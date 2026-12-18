import { AlertCircle } from "lucide-react";

interface ErrorNoticeProps {
  message: string;
}

/** Inline failure surface for a search request. */
export default function ErrorNotice({ message }: ErrorNoticeProps) {
  return (
    <div className="error-notice" role="alert">
      <div className="error-notice-header">
        <AlertCircle />
        <h3 className="error-notice-title">Pencarian gagal</h3>
      </div>

      <p className="error-notice-message">{message}</p>
    </div>
  );
}
