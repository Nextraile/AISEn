import { useRef } from "react";

import { useRevealAnimation } from "@/animations/reveal";
import SearchResultCard from "@/components/search/SearchResultCard";
import type { JournalResource } from "@/types/search";

interface SearchResultsProps {
  results: JournalResource[];
  query: string;
}

/** The result list; each card is a focus target for citation jumps. */
export default function SearchResults({ results, query }: SearchResultsProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  useRevealAnimation(containerRef, results);

  return (
    <div ref={containerRef} className="search-results">
      {results.map((result) => (
        <div
          key={result.meta.rank}
          id={`document-${result.meta.rank}`}
          tabIndex={-1}
          className="search-results-item"
        >
          <SearchResultCard result={result} query={query} />
        </div>
      ))}
    </div>
  );
}
