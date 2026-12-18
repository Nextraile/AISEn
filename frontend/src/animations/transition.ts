import { useGSAP } from "@gsap/react";
import { gsap } from "gsap";
import type { RefObject } from "react";

/**
 * Transition animation: the options drop-down scaling in.
 * The panel only exists while open, so the effect is keyed on `open`.
 */
export function useTransitionAnimation(
  panelRef: RefObject<HTMLDivElement | null>,
  open: boolean
) {
  useGSAP(
    () => {
      const panel = panelRef.current;

      if (!panel || !open) {
        return;
      }

      if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
        return;
      }

      gsap.fromTo(
        panel,
        { opacity: 0, y: -8, scale: 0.97 },
        { opacity: 1, y: 0, scale: 1, duration: 0.22, ease: "power2.out" }
      );
    },
    { dependencies: [open], revertOnUpdate: true }
  );
}
