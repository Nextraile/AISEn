import { ChevronLeft, ChevronRight } from "lucide-react";

interface PaginationProps {
  page: number;
  totalPages: number;
  rangeStart: number;
  rangeEnd: number;
  totalItems: number;
  onPrevious: () => void;
  onNext: () => void;
}

/** Sticky footer with the slice being shown and the page controls. */
export default function Pagination({
  page,
  totalPages,
  rangeStart,
  rangeEnd,
  totalItems,
  onPrevious,
  onNext,
}: PaginationProps) {
  return (
    <nav className="pagination" aria-label="Halaman hasil pencarian">
      <p className="pagination-summary">
        Menampilkan {rangeStart}–{rangeEnd} dari {totalItems} dokumen
      </p>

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
