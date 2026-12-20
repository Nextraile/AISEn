import { Search } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useLocation, useSearchParams } from "react-router";

import { useEntranceAnimation } from "@/animations/entrance";
import { searchConfig } from "@/config/search";
import EmptyState from "@/components/feedback/EmptyState";
import ErrorNotice from "@/components/feedback/ErrorNotice";
import LoadingState from "@/components/feedback/LoadingState";
import AiNotice from "@/components/search/AiNotice";
import AiSummary from "@/components/search/AiSummary";
import OptionsMenu from "@/components/search/OptionsMenu";
import Pagination from "@/components/search/Pagination";
import SearchBar from "@/components/search/SearchBar";
import SearchResults from "@/components/search/SearchResults";
import { useDebouncedValue } from "@/hooks/useDebouncedValue";
import { useSearchDocuments } from "@/hooks/useSearchDocuments";
import SearchLayout from "@/layouts/SearchLayout";
import { getJournalYearRange } from "@/utils/date";
import { scrollToDocument } from "@/utils/scroll";

// Remount the page whenever the search URL changes, so all state derives
// from the new query.
export default function SearchPage() {
  const location = useLocation();

  return <SearchPageContent key={location.search} />;
}

function SearchPageContent() {
  const [searchParams, setSearchParams] = useSearchParams();

  const query = searchParams.get("q") ?? "";

  const [input, setInput] = useState(query);
  const [page, setPage] = useState(1);
  const [relevance, setRelevance] = useState(searchConfig.relevancePresets.medium);
  const [optionsOpen, setOptionsOpen] = useState(false);
  const [pendingCitation, setPendingCitation] = useState<number | null>(null);

  const pageRef = useRef<HTMLElement>(null);
  const debouncedRelevance = useDebouncedValue(relevance, searchConfig.searchDebounceMs);

  useEntranceAnimation(pageRef);

  const { state } = useSearchDocuments(query, debouncedRelevance);
  const loading = state.status === "loading";
  const error = state.status === "error" ? state.error.message : null;
  const response = state.status === "success" ? state.data : null;
  const results = response?.data ?? [];
  const meta = response?.meta;
  const journalYearRange = getJournalYearRange(
    results.map((result) => result.attributes)
  );
  const totalPages = Math.max(1, Math.ceil(results.length / searchConfig.resultsPerPage));
  const pageStart = (page - 1) * searchConfig.resultsPerPage;
  const paginatedResults = results.slice(pageStart, pageStart + searchConfig.resultsPerPage);

  // After jumping to the page that holds the cited document, scroll to it.
  useEffect(() => {
    if (pendingCitation === null) {
      return;
    }

    scrollToDocument(pendingCitation);
  }, [pendingCitation, page]);

  function handleSearch() {
    const trimmedInput = input.trim();

    if (!trimmedInput) {
      return;
    }

    setSearchParams({ q: trimmedInput });
  }

  function handleClearSearch() {
    setInput("");
    setSearchParams({});
  }

  // A new relevance level is a new result set: start from its first page.
  function handleRelevanceChange(value: number) {
    setRelevance(value);
    setPage(1);
  }

  function handleCitationClick(rank: number) {
    const targetPage = Math.ceil(rank / searchConfig.resultsPerPage);

    if (targetPage === page) {
      scrollToDocument(rank);
      return;
    }

    setPendingCitation(rank);
    setPage(targetPage);
  }

  return (
    <SearchLayout pageRef={pageRef}>
      <section data-animate className="search-page-search">
        <div className="search-page-search-inner">
          <div className="search-page-heading">
            <div className="search-page-heading-text">
              <h2 className="search-page-title">Temukan Penelitian</h2>
              <p className="search-page-subtitle">
                Cari publikasi akademik menggunakan fitur pencarian berbasis
                kecerdasan buatan.
              </p>
            </div>

            <OptionsMenu
              open={optionsOpen}
              relevance={relevance}
              onToggle={() => setOptionsOpen((previous) => !previous)}
              onClose={() => setOptionsOpen(false)}
              onRelevanceChange={handleRelevanceChange}
            />
          </div>

          <SearchBar
            value={input}
            onChange={setInput}
            onSubmit={handleSearch}
            onClear={handleClearSearch}
          />

          {loading && (
            <div className="ai-summary-skeleton" aria-hidden="true">
              <div className="ai-summary-skeleton-header">
                <span className="skeleton-line skeleton-icon" />
                <div className="ai-summary-skeleton-heading">
                  <span className="skeleton-line skeleton-eyebrow" />
                  <span className="skeleton-line skeleton-title" />
                  <span className="skeleton-line skeleton-subtitle" />
                </div>
              </div>
              <div className="ai-summary-skeleton-body">
                <span className="skeleton-line" />
                <span className="skeleton-line" />
                <span className="skeleton-line skeleton-short" />
              </div>
            </div>
          )}

          {meta?.status === "full" && meta.summary && (
            <AiSummary
              summary={meta.summary}
              resultCount={results.length}
              yearRange={journalYearRange}
              onCitationClick={handleCitationClick}
            />
          )}

          {meta?.status === "list_only" && meta.summary_error && (
            <AiNotice message={meta.summary_error} />
          )}
        </div>
      </section>

      <section className="search-page-results">
        {!query ? (
          <EmptyState
            icon={<Search />}
            title="Mulai pencarian"
            description="Masukkan topik, permasalahan, atau konsep penelitian yang ingin kamu temukan."
          />
        ) : (
          <>
            <div className="search-page-results-heading">
              <p className="search-page-results-label">Hasil pencarian untuk</p>
              <h2 className="search-page-results-query">"{query}"</h2>

              {!loading && !error && (
                <p className="search-page-results-count">
                  {results.length} dokumen ditemukan
                </p>
              )}
            </div>

            {loading && <LoadingState />}

            {!loading && error && <ErrorNotice message={error} />}

            {!loading && !error && results.length === 0 && (
              <EmptyState
                icon={<Search />}
                title="Tidak ada dokumen ditemukan"
                description={
                  meta?.guidance?.join(" ") ||
                  "Coba gunakan kata kunci atau deskripsi yang berbeda."
                }
              />
            )}

            {!loading && !error && results.length > 0 && (
              <>
                <SearchResults results={paginatedResults} />

                {totalPages > 1 && (
                  <Pagination
                    page={page}
                    totalPages={totalPages}
                    rangeStart={pageStart + 1}
                    rangeEnd={Math.min(
                      pageStart + searchConfig.resultsPerPage,
                      results.length
                    )}
                    totalItems={results.length}
                    onPrevious={() => setPage((current) => current - 1)}
                    onNext={() => setPage((current) => current + 1)}
                  />
                )}
              </>
            )}
          </>
        )}
      </section>
    </SearchLayout>
  );
}
