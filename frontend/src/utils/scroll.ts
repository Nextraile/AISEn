/** Scroll to the result card for `rank` and focus it for keyboard users. */
export function scrollToDocument(rank: number): void {
  const target = document.getElementById(`document-${rank}`);

  target?.scrollIntoView({ behavior: "smooth", block: "center" });
  target?.focus({ preventScroll: true });
}
