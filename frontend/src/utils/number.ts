/** Similarity score (0..1) as a clamped whole percentage, or null if unusable. */
export function toMatchPercentage(score: number): number | null {
  if (!Number.isFinite(score)) {
    return null;
  }
  return Math.round(Math.max(0, Math.min(100, score * 100)));
}
