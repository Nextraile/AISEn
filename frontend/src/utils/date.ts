/**
 * Earliest and latest publication year across results, as "2021–2024",
 * or a single year when they all match. Null when no date parses.
 */
export function getJournalYearRange(
  results: { date: string | null | undefined }[]
): string | null {
  const years = results
    .map((result) => result.date?.match(/^(\d{4})(?:-\d{1,2}){0,2}$/)?.[1])
    .filter((year): year is string => year !== undefined)
    .map(Number)
    .filter((year) => year >= 1000 && year <= 9999);

  if (years.length === 0) {
    return null;
  }

  const firstYear = Math.min(...years);
  const lastYear = Math.max(...years);
  return firstYear === lastYear ? String(firstYear) : `${firstYear}–${lastYear}`;
}
