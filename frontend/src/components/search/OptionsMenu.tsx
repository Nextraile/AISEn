import { ChevronDown, Settings } from "lucide-react";
import { useRef } from "react";

import { useTransitionAnimation } from "@/animations/transition";
import { RELEVANCE_OPTIONS } from "@/config/search";

interface OptionsMenuProps {
  open: boolean;
  relevance: number;
  onToggle: () => void;
  onClose: () => void;
  onRelevanceChange: (value: number) => void;
}

/** Settings dropdown: the relevance preset buttons. */
export default function OptionsMenu({
  open,
  relevance,
  onToggle,
  onClose,
  onRelevanceChange,
}: OptionsMenuProps) {
  const panelRef = useRef<HTMLDivElement>(null);
  useTransitionAnimation(panelRef, open);

  const triggerClass = open
    ? "options-menu-trigger options-menu-trigger-open"
    : "options-menu-trigger";

  return (
    <div className="options-menu">
      <button
        type="button"
        onClick={onToggle}
        aria-label="Pengaturan pencarian"
        aria-expanded={open}
        className={triggerClass}
      >
        <Settings className="options-menu-trigger-icon" />
        <span className="options-menu-trigger-label">Options</span>
        <ChevronDown className="options-menu-trigger-chevron" />
      </button>

      {open && (
        <div ref={panelRef} className="options-menu-panel">
          <div className="options-menu-header">
            <h3 className="options-menu-title">Preferensi Pencarian</h3>

            <button
              type="button"
              onClick={onClose}
              aria-label="Tutup pengaturan"
              className="options-menu-close"
            >
              ×
            </button>
          </div>

          <div className="options-menu-section">
            <p className="options-menu-section-title">Relevansi data</p>

            <div
              className="options-menu-relevance"
              role="group"
              aria-label="Relevansi data"
            >
              {RELEVANCE_OPTIONS.map((option) => {
                const active = relevance === option.value;
                const optionClass = active
                  ? "options-menu-relevance-option options-menu-relevance-option-active"
                  : "options-menu-relevance-option";

                return (
                  <button
                    key={option.key}
                    type="button"
                    onClick={() => onRelevanceChange(option.value)}
                    aria-pressed={active}
                    className={optionClass}
                  >
                    <span className="options-menu-relevance-label">{option.label}</span>
                    <span className="options-menu-relevance-value">
                      {option.value.toFixed(2)}
                    </span>
                  </button>
                );
              })}
            </div>

            <p className="options-menu-hint">
              Nilai lebih tinggi = hasil lebih ketat. Diperbarui otomatis.
            </p>
          </div>

          <div className="options-menu-divider" />

          <p className="options-menu-description">
            Pengaturan ini akan memengaruhi preferensi relevansi hasil
            pencarian.
          </p>
        </div>
      )}
    </div>
  );
}
