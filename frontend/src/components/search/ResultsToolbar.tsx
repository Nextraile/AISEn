import { ArrowDownUp, CalendarDays } from "lucide-react";

export type SortKey = "relevance" | "newest" | "oldest" | "title";

interface ResultsToolbarProps {
  count: number;
  years: string[];
  year: string;
  sort: SortKey;
  onYearChange: (value: string) => void;
  onSortChange: (value: SortKey) => void;
}

const SORT_OPTIONS = [
  { value: "relevance", label: "Relevansi" },
  { value: "newest", label: "Terbaru" },
  { value: "oldest", label: "Terlama" },
  { value: "title", label: "Judul A–Z" },
] as const;

/** Client-side controls over the already-fetched result set. */
export default function ResultsToolbar({
  count,
  years,
  year,
  sort,
  onYearChange,
  onSortChange,
}: ResultsToolbarProps) {
  return (
    <div className="results-toolbar">
      <p className="results-toolbar-count">
        Menampilkan <strong>{count}</strong> dokumen
      </p>

      <div className="results-toolbar-controls">
        <label className="results-toolbar-field">
          <ArrowDownUp />
          <span>Urutkan</span>
          <select
            value={sort}
            onChange={(event) => onSortChange(event.target.value as SortKey)}
          >
            {SORT_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
        </label>

        <label className="results-toolbar-field">
          <CalendarDays />
          <span>Tahun</span>
          <select value={year} onChange={(event) => onYearChange(event.target.value)}>
            <option value="all">Semua tahun</option>
            {years.map((value) => (
              <option key={value} value={value}>
                {value}
              </option>
            ))}
          </select>
        </label>
      </div>
    </div>
  );
}
