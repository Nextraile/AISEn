import { LoaderCircle } from "lucide-react";

/** Spinner shown while a search request is in flight. */
export default function LoadingState() {
  return (
    <div className="loading-state" role="status">
      <LoaderCircle className="loading-state-icon" />
      <p className="loading-state-text">Sedang mencari dokumen yang relevan...</p>
    </div>
  );
}
