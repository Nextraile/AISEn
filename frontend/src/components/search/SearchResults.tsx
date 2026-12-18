import { useRef } from "react";

import { useRevealAnimation } from "@/animations/reveal";
import SearchResultCard from "@/components/search/SearchResultCard";
import type { SearchResult } from "@/types/search";

interface SearchResultsProps {
  results: SearchResult[];
}

/** The result list; each card is a focus target for citation jumps. */
export default function SearchResults({ results }: SearchResultsProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  useRevealAnimation(containerRef, results);

  return (
    <div ref={containerRef} className="search-results">
      {results.map((result) => (
        <div
          key={result.peringkat}
          id={`document-${result.peringkat}`}
          tabIndex={-1}
          className="search-results-item"
        >
          <SearchResultCard result={result} />
        </div>
      ))}
    </div>
  );
}
