import { useCallback, useState } from "react";

const STORAGE_KEY = "aisen.recent-searches";
const MAX_RECENT = 5;

function readRecent(): string[] {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed
      .filter((item): item is string => typeof item === "string" && item.trim().length > 0)
      .slice(0, MAX_RECENT);
  } catch {
    return [];
  }
}

/** Recent queries kept in localStorage, newest first and case-insensitively unique. */
export function useRecentSearches() {
  const [recent, setRecent] = useState<string[]>(readRecent);

  const remember = useCallback(
    (query: string) => {
      const trimmed = query.trim();
      if (!trimmed) return;

      const next = [
        trimmed,
        ...recent.filter(
          (item) => item.toLocaleLowerCase() !== trimmed.toLocaleLowerCase()
        ),
      ].slice(0, MAX_RECENT);

      setRecent(next);
      try {
        window.localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
      } catch {
        // Storage can be disabled (private mode); the in-memory list still works.
      }
    },
    [recent]
  );

  const clear = useCallback(() => {
    setRecent([]);
    try {
      window.localStorage.removeItem(STORAGE_KEY);
    } catch {
      // Nothing to clean up when storage is unavailable.
    }
  }, []);

  return { recent, remember, clear };
}
