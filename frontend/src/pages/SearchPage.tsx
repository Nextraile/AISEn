import { RefreshCw, Search } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { CalendarDays, Search, SlidersHorizontal } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useLocation, useSearchParams } from "react-router";

import { useEntranceAnimation } from "@/animations/entrance";
import { searchConfig, RELEVANCE_OPTIONS } from "@/config/search";
import EmptyState from "@/components/feedback/EmptyState";
import ErrorNotice from "@/components/feedback/ErrorNotice";
import LoadingState from "@/components/feedback/LoadingState";
import AiNotice from "@/components/search/AiNotice";
import AiSummary from "@/components/search/AiSummary";
import OptionsMenu from "@/components/search/OptionsMenu";
import Pagination from "@/components/search/Pagination";
import ResultsToolbar from "@/components/search/ResultsToolbar";
import type { SortKey } from "@/components/search/ResultsToolbar";
import SearchBar from "@/components/search/SearchBar";
import SearchResults from "@/components/search/SearchResults";
import SearchSuggestions from "@/components/search/SearchSuggestions";
import type { CitationSource } from "@/components/search/SummaryText";
import { useRecentSearches } from "@/hooks/useRecentSearches";
import { useSearchDocuments } from "@/hooks/useSearchDocuments";
import SearchLayout from "@/layouts/SearchLayout";
import { getJournalYearRange } from "@/utils/date";
import { scrollToDocument } from "@/utils/scroll";

const THRESHOLD_FLOOR = 0.1;
const THRESHOLD_CEILING = 0.9;

function clampThreshold(value: number): number {
  return Math.min(THRESHOLD_CEILING, Math.max(THRESHOLD_FLOOR, value));
}

/** Next preset (or one step) below the current threshold, for the no-results shortcut. */
function lowerThreshold(value: number): number {
  const below = RELEVANCE_OPTIONS.map((option) => option.value).filter(
    (preset) => preset < value - 0.001
  );
  if (below.length > 0) {
    return Math.max(...below);
  }
  return clampThreshold(Math.round((value - 0.1) * 100) / 100);
}

/** Normalized YYYY-MM-DD key so partial dates still sort in order. */
function dateKey(date?: string): string {
  const match = date?.match(/^(\d{4})(?:-(\d{1,2}))?(?:-(\d{1,2}))?/);
  if (!match) return "";
  const [, year, month = "00", day = "00"] = match;
  return `${year}-${month.padStart(2, "0")}-${day.padStart(2, "0")}`;
}

function yearOf(date?: string): string | null {
  return dateKey(date).slice(0, 4) || null;
}

// Remount the page whenever the search URL changes, so all state derives
// from the new query/threshold.
export default function SearchPage() {
  const location = useLocation();

  return <SearchPageContent key={location.search} />;
}

function SearchPageContent() {
  const [searchParams, setSearchParams] = useSearchParams();

  const query = searchParams.get("q") ?? "";
  const thresholdParam = searchParams.get("threshold");
  const parsedThreshold = thresholdParam === null ? Number.NaN : Number(thresholdParam);
  const relevance = Number.isFinite(parsedThreshold)
    ? clampThreshold(parsedThreshold)
    : searchConfig.defaultThreshold;
  const suggestedThreshold = lowerThreshold(relevance);

  const [input, setInput] = useState(query);
  const [page, setPage] = useState(1);
  const [sort, setSort] = useState<SortKey>("relevance");
  const [year, setYear] = useState("all");
  const [optionsOpen, setOptionsOpen] = useState(false);
  const [pendingCitation, setPendingCitation] = useState<number | null>(null);

  const pageRef = useRef<HTMLElement>(null);
  const { recent, remember, clear } = useRecentSearches();

  useEntranceAnimation(pageRef);

  const { state, refetch } = useSearchDocuments(query, debouncedRelevance);
  const { state } = useSearchDocuments(query, relevance);
  const loading = state.status === "loading";
  const apiError = state.status === "error" ? state.error : null;
  const error = apiError?.message ?? null;
  const response = state.status === "success" ? state.data : null;
  const results = useMemo(() => response?.data ?? [], [response]);
  const meta = response?.meta;
  const displayThreshold =
    typeof meta?.threshold === "number" ? meta.threshold : relevance;
  const journalYearRange = getJournalYearRange(
    results.map((result) => result.attributes)
  );

  const availableYears = useMemo(() => {
    const years = results
      .map((result) => yearOf(result.attributes.date))
      .filter((value): value is string => value !== null);
    return [...new Set(years)].sort((a, b) => b.localeCompare(a));
  }, [results]);

  const visibleResults = useMemo(() => {
    const sorted = [...results];

    if (sort === "newest") {
      sorted.sort(
        (a, b) =>
          dateKey(b.attributes.date).localeCompare(dateKey(a.attributes.date)) ||
          a.meta.rank - b.meta.rank
      );
    } else if (sort === "oldest") {
      sorted.sort(
        (a, b) =>
          dateKey(a.attributes.date).localeCompare(dateKey(b.attributes.date)) ||
          a.meta.rank - b.meta.rank
      );
    } else if (sort === "title") {
      sorted.sort((a, b) =>
        a.attributes.title.localeCompare(b.attributes.title, "id")
      );
    }

    return year === "all"
      ? sorted
      : sorted.filter((result) => yearOf(result.attributes.date) === year);
  }, [results, sort, year]);

  const citationSources: CitationSource[] = results.map((result) => ({
    rank: result.meta.rank,
    title: result.attributes.title,
    authors: result.attributes.authors,
    score: result.meta.score,
  }));

  const totalPages = Math.max(
    1,
    Math.ceil(visibleResults.length / searchConfig.resultsPerPage)
  );
  const pageStart = (page - 1) * searchConfig.resultsPerPage;
  const paginatedResults = visibleResults.slice(
    pageStart,
    pageStart + searchConfig.resultsPerPage
  );

  // After jumping to the page that holds the cited document, scroll to it.
  useEffect(() => {
    if (pendingCitation === null) {
      return;
    }

    scrollToDocument(pendingCitation);
  }, [pendingCitation, page]);

  function runSearch(nextQuery: string) {
    const trimmedInput = nextQuery.trim();

    if (!trimmedInput) {
      return;
    }

    remember(trimmedInput);
    setSearchParams({ q: trimmedInput, threshold: String(relevance) });
  }

  function handleSearch() {
    runSearch(input);
  }

  function handleClearSearch() {
    setInput("");
    setSearchParams({});
  }

  // URL is the source of truth: changing the threshold is a new result set.
  function handleRelevanceChange(value: number) {
    const next = clampThreshold(value);
    const params: Record<string, string> = { threshold: String(next) };

    if (query) {
      params.q = query;
    }

    setSearchParams(params, { replace: true });
  }

  function handleSortChange(value: SortKey) {
    setSort(value);
    setPage(1);
  }

  function handleYearChange(value: string) {
    setYear(value);
    setPage(1);
  }

  function handleCitationClick(rank: number) {
    const index = visibleResults.findIndex((result) => result.meta.rank === rank);

    // The cited document may be filtered out; restore the default view first.
    if (index < 0) {
      setYear("all");
      setSort("relevance");
      setPage(Math.ceil(rank / searchConfig.resultsPerPage));
      setPendingCitation(rank);
      return;
    }

    const targetPage = Math.floor(index / searchConfig.resultsPerPage) + 1;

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
              sources={citationSources}
              onCitationClick={handleCitationClick}
            />
          )}

          {meta?.status === "list_only" && meta.summary_error && (
            <AiNotice
              message={meta.summary_error}
              action={
                <button
                  type="button"
                  className="ai-notice-retry"
                  onClick={refetch}
                >
                  <RefreshCw /> Coba buat ringkasan lagi
                </button>
              }
            />
          )}
        </div>
      </section>

      <section className="search-page-results">
        {!query ? (
          <>
            <EmptyState
              icon={<Search />}
              title="Mulai pencarian"
              description="Masukkan topik, permasalahan, atau konsep penelitian yang ingin kamu temukan."
            />
            <SearchSuggestions
              recent={recent}
              onPick={runSearch}
              onClearRecent={clear}
            />
          </>
        ) : (
          <>
            <div className="search-page-results-heading">
              <p className="search-page-results-label">Hasil pencarian untuk</p>
              <h2 className="search-page-results-query">"{query}"</h2>

              {!loading && !error && (
                <p className="search-page-results-count">
                  {results.length} dokumen ditemukan
                  <span className="search-page-results-threshold">
                    · ambang {displayThreshold.toFixed(2)}
                  </span>
                </p>
              )}
            </div>

            {loading && <LoadingState />}

            {!loading && apiError && (
              <ErrorNotice
                key={`${apiError.status ?? "x"}-${apiError.retryAfterSeconds ?? 0}-${apiError.message}`}
                message={apiError.message}
                status={apiError.status}
                retryAfterSeconds={apiError.retryAfterSeconds}
                onRetry={refetch}
              />
            )}

            {!loading && !error && results.length === 0 && (
              <EmptyState
                icon={<Search />}
                title="Tidak ada dokumen ditemukan"
                description={
                  typeof meta?.best_score === "number"
                    ? `Tidak ada hasil yang melewati ambang ${meta.threshold.toFixed(2)}. Skor kemiripan tertinggi: ${(meta.best_score * 100).toFixed(0)}%.`
                    : "Coba gunakan kata kunci atau deskripsi yang berbeda."
                }
                details={meta?.guidance?.length ? meta.guidance : undefined}
                action={
                  <button
                    type="button"
                    className="empty-state-action-button"
                    onClick={() => handleRelevanceChange(suggestedThreshold)}
                  >
                    <SlidersHorizontal />
                    Turunkan ambang ke {suggestedThreshold.toFixed(2)}
                  </button>
                }
              />
            )}

            {!loading && !error && results.length > 0 && (
              <>
                <ResultsToolbar
                  count={visibleResults.length}
                  years={availableYears}
                  year={year}
                  sort={sort}
                  onSortChange={handleSortChange}
                  onYearChange={handleYearChange}
                />

                {visibleResults.length === 0 ? (
                  <EmptyState
                    icon={<CalendarDays />}
                    title="Tidak ada dokumen untuk tahun ini"
                    description={`Tidak ada hasil untuk tahun ${year} pada pencarian ini.`}
                    action={
                      <button
                        type="button"
                        className="empty-state-action-button"
                        onClick={() => handleYearChange("all")}
                      >
                        Tampilkan semua tahun
                      </button>
                    }
                  />
                ) : (
                  <>
                    <SearchResults
                      results={paginatedResults}
                      query={query}
                    />

                    {totalPages > 1 && (
                      <Pagination
                        page={page}
                        totalPages={totalPages}
                        onPrevious={() => setPage((current) => current - 1)}
                        onNext={() => setPage((current) => current + 1)}
                      />
                    )}
                  </>
                )}
              </>
            )}
          </>
        )}
      </section>
    </SearchLayout>
  );
}
