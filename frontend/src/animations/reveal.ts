import { useGSAP } from "@gsap/react";
import { gsap } from "gsap";
import { useMemo, type RefObject } from "react";

import type { JournalResource } from "@/types/search";

/**
 * Reveal animation: staggered entrance for the result cards.
 * Keyed on the visible ranks so pagination replays it while an unrelated
 * re-render does not.
 */
export function useRevealAnimation(
  containerRef: RefObject<HTMLDivElement | null>,
  results: JournalResource[]
) {
  const resultKey = useMemo(
    () => results.map((result) => result.meta.rank).join(","),
    [results]
  );

  useGSAP(
    () => {
      const container = containerRef.current;

      if (!container) {
        return;
      }

      if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
        return;
      }

      gsap.fromTo(
        container.querySelectorAll(".search-results-item"),
        { opacity: 0, y: 12 },
        {
          opacity: 1,
          y: 0,
          duration: 0.45,
          stagger: 0.07,
          ease: "power2.out",
        }
      );
    },
    { dependencies: [resultKey], revertOnUpdate: true }
  );
}
