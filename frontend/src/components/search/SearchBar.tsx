import { Search, X } from "lucide-react";

interface SearchBarProps {
  value: string;
  onChange: (value: string) => void;
  onSubmit: () => void;
  onClear: () => void;
  placeholder?: string;
}

/** Query input with a clear button and a submit button. */
export default function SearchBar({
  value,
  onChange,
  onSubmit,
  onClear,
  placeholder = "Cari penelitian, topik, atau penulis...",
}: SearchBarProps) {
  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        onSubmit();
      }}
      className="search-bar"
    >
      <Search className="search-bar-icon" />

      <input
        type="text"
        value={value}
        onChange={(event) => onChange(event.target.value)}
        placeholder={placeholder}
        aria-label="Kata kunci pencarian"
        className="search-bar-input"
      />

      {value && (
        <button
          type="button"
          onClick={onClear}
          aria-label="Hapus pencarian"
          className="search-bar-clear"
        >
          <X />
        </button>
      )}

      <button type="submit" className="search-bar-submit">
        Cari
      </button>
    </form>
  );
}
