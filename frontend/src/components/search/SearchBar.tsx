import { Search, X } from "lucide-react";
import { useEffect, useRef } from "react";

interface SearchBarProps {
  value: string;
  onChange: (value: string) => void;
  onSubmit: () => void;
  onClear: () => void;
  placeholder?: string;
}

/** Query input with a clear button, a submit button, and a `/` focus shortcut. */
export default function SearchBar({
  value,
  onChange,
  onSubmit,
  onClear,
  placeholder = "Cari penelitian, topik, atau penulis...",
}: SearchBarProps) {
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    function handleShortcut(event: KeyboardEvent) {
      if (event.key !== "/" || event.metaKey || event.ctrlKey || event.altKey) {
        return;
      }

      const target = event.target as HTMLElement | null;
      if (
        target?.tagName === "INPUT" ||
        target?.tagName === "TEXTAREA" ||
        target?.isContentEditable
      ) {
        return;
      }

      event.preventDefault();
      inputRef.current?.focus();
    }

    window.addEventListener("keydown", handleShortcut);
    return () => window.removeEventListener("keydown", handleShortcut);
  }, []);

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
        ref={inputRef}
        type="text"
        value={value}
        onChange={(event) => onChange(event.target.value)}
        placeholder={placeholder}
        aria-label="Kata kunci pencarian"
        aria-keyshortcuts="/"
        className="search-bar-input"
      />

      {!value && (
        <kbd className="search-bar-shortcut" aria-hidden="true">
          /
        </kbd>
      )}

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
