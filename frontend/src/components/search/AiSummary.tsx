import { BookOpen, Copy } from "lucide-react";
import { useState } from "react";

import SummaryText from "@/components/search/SummaryText";
import type { CitationSource } from "@/components/search/SummaryText";
import { SUMMARY_SOURCE_LIMIT } from "@/config/search";
import { copyText } from "@/utils/format";

interface AiSummaryProps {
  summary: string;
  resultCount: number;
  yearRange: string | null;
  sources: CitationSource[];
  onCitationClick: (rank: number) => void;
}

/** The Gemini overview above the result list, with clickable citations. */
export default function AiSummary({
  summary,
  resultCount,
  yearRange,
  sources,
  onCitationClick,
}: AiSummaryProps) {
  const [copied, setCopied] = useState(false);

  const sections = summary
    .split(/\n{2,}/)
    .map((section) => section.trim())
    .filter(Boolean);

  const sourceCount = Math.min(resultCount, SUMMARY_SOURCE_LIMIT);
  const rangeLabel = yearRange ? ` · ${yearRange}` : "";

  async function handleCopy() {
    const ok = await copyText(summary);
    if (!ok) return;
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1800);
  }

  return (
    <section className="ai-summary" aria-labelledby="ai-summary-title">
      <div className="ai-summary-header">
        <div className="ai-summary-icon">
          <BookOpen />
        </div>

        <div className="ai-summary-heading">
          <p className="ai-summary-eyebrow">AI overview</p>
          <h3 id="ai-summary-title" className="ai-summary-title">
            Ringkasan penelitian
          </h3>
          <p className="ai-summary-subtitle">
            Berdasarkan {sourceCount} jurnal paling relevan{rangeLabel}
          </p>
        </div>

        <button
          type="button"
          className="ai-summary-copy"
          onClick={() => void handleCopy()}
        >
          <Copy />
          {copied ? "Tersalin" : "Salin ringkasan"}
        </button>
      </div>

      <div className="ai-summary-content">
        {sections.map((section, index) => (
          <p key={`${index}-${section.slice(0, 24)}`}>
            <SummaryText
              text={section}
              sources={sources}
              onCitationClick={onCitationClick}
            />
          </p>
        ))}
      </div>

      <div className="ai-summary-footer">
        <span className="ai-summary-source-dot" aria-hidden="true" />
        Referensi [n] merujuk ke nomor dokumen pada hasil pencarian. Arahkan
        kursor ke [n] untuk melihat detailnya.
      </div>
    </section>
  );
}
