import { ChevronLeft, ChevronRight } from "lucide-react";

interface PaginationProps {
  page: number;
  totalPages: number;
  onPrevious: () => void;
  onNext: () => void;
}

/** Page controls shown after the result list, in normal document flow. */
export default function Pagination({
  page,
  totalPages,
  onPrevious,
  onNext,
}: PaginationProps) {
  return (
    <nav className="pagination" aria-label="Halaman hasil pencarian">
      <div className="pagination-controls">
        <button
          type="button"
          className="pagination-button"
          onClick={onPrevious}
          disabled={page === 1}
          aria-label="Halaman sebelumnya"
        >
          <ChevronLeft />
          <span>Sebelumnya</span>
        </button>

        <span className="pagination-page" aria-current="page">
          {page} / {totalPages}
        </span>

        <button
          type="button"
          className="pagination-button"
          onClick={onNext}
          disabled={page === totalPages}
          aria-label="Halaman berikutnya"
        >
          <span>Berikutnya</span>
          <ChevronRight />
        </button>
      </div>
    </nav>
  );
}
