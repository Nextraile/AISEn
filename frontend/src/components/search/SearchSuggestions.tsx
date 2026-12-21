import { Clock3, Lightbulb, X } from "lucide-react";

interface SearchSuggestionsProps {
  recent: string[];
  onPick: (query: string) => void;
  onClearRecent: () => void;
}

const EXAMPLES = [
  "kualitas air sungai",
  "pembangunan desa",
  "pariwisata",
  "pendidikan tinggi",
  "kesehatan masyarakat",
];

/** Starter chips shown before the first search, so an empty box isn't a dead end. */
export default function SearchSuggestions({
  recent,
  onPick,
  onClearRecent,
}: SearchSuggestionsProps) {
  return (
    <div className="search-suggestions">
      {recent.length > 0 && (
        <section className="search-suggestions-group">
          <div className="search-suggestions-heading">
            <h4>
              <Clock3 /> Pencarian terakhir
            </h4>
            <button
              type="button"
              className="search-suggestions-clear"
              onClick={onClearRecent}
            >
              <X /> Hapus
            </button>
          </div>
          <div className="search-suggestions-chips">
            {recent.map((item) => (
              <button
                key={item}
                type="button"
                className="search-suggestion-chip"
                onClick={() => onPick(item)}
              >
                {item}
              </button>
            ))}
          </div>
        </section>
      )}

      <section className="search-suggestions-group">
        <div className="search-suggestions-heading">
          <h4>
            <Lightbulb /> Coba contoh topik
          </h4>
        </div>
        <div className="search-suggestions-chips">
          {EXAMPLES.map((item) => (
            <button
              key={item}
              type="button"
              className="search-suggestion-chip"
              onClick={() => onPick(item)}
            >
              {item}
            </button>
          ))}
        </div>
      </section>
    </div>
  );
}
