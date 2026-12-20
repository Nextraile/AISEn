import type { ReactNode } from "react";

const MIN_TOKEN_LENGTH = 3;

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/**
 * Wraps literal words from `query` that appear in `text` in <mark>.
 * Semantic matches with no shared word are left untouched.
 */
export function highlightQuery(text: string, query: string): ReactNode {
  const tokens = query
    .toLocaleLowerCase()
    .split(/[^\p{L}\p{N}]+/u)
    .filter((token) => token.length >= MIN_TOKEN_LENGTH);

  if (tokens.length === 0) {
    return text;
  }

  // Longest first so "pembangunan desa" highlights before "desa".
  const unique = [...new Set(tokens)].sort((a, b) => b.length - a.length);
  const pattern = new RegExp(`(${unique.map(escapeRegExp).join("|")})`, "giu");
  const matches = new Set(unique);

  return text.split(pattern).map((part, index) =>
    matches.has(part.toLocaleLowerCase()) ? (
      <mark key={index} className="search-highlight">
        {part}
      </mark>
    ) : (
      part
    )
  );
}
