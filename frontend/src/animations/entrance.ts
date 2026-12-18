import { useGSAP } from "@gsap/react";
import { gsap } from "gsap";
import type { RefObject } from "react";

/**
 * Entrance animation: staggered fade-in for the search page sections marked
 * with `data-animate`. Runs once per mount, scoped to the page element.
 */
export function useEntranceAnimation(scopeRef: RefObject<HTMLElement | null>) {
  useGSAP(
    () => {
      if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
        return;
      }

      gsap.from("[data-animate]", {
        opacity: 0,
        y: 14,
        duration: 0.55,
        stagger: 0.12,
        ease: "power2.out",
      });
    },
    { scope: scopeRef }
  );
}
