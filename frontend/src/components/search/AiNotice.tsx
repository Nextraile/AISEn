interface AiNoticeProps {
  message: string;
}

/** Shown when the AI summary is unavailable but the journal list is not. */
export default function AiNotice({ message }: AiNoticeProps) {
  return (
    <div className="ai-notice" role="status">
      Ringkasan AI belum tersedia: {message}
    </div>
  );
}
