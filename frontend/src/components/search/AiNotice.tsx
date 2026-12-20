import type { ReactNode } from "react";

interface AiNoticeProps {
  message: string;
  action?: ReactNode;
}

/** Shown when the AI summary is unavailable but the journal list is not. */
export default function AiNotice({ message, action }: AiNoticeProps) {
  return (
    <div className="ai-notice" role="status">
      <span>Ringkasan AI belum tersedia: {message}</span>
      {action && <div className="ai-notice-action">{action}</div>}
    </div>
  );
}
