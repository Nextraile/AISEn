import { BookOpen } from "lucide-react";

import SummaryText from "@/components/search/SummaryText";
import { SUMMARY_SOURCE_LIMIT } from "@/config/search";

interface AiSummaryProps {
  summary: string;
  resultCount: number;
  yearRange: string | null;
  onCitationClick: (rank: number) => void;
}

/** The Gemini overview above the result list, with clickable citations. */
export default function AiSummary({
  summary,
  resultCount,
  yearRange,
  onCitationClick,
}: AiSummaryProps) {
  const sections = summary
    .split(/\n{2,}/)
    .map((section) => section.trim())
    .filter(Boolean);

  const sourceCount = Math.min(resultCount, SUMMARY_SOURCE_LIMIT);
  const rangeLabel = yearRange ? ` · ${yearRange}` : "";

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
      </div>

      <div className="ai-summary-content">
        {sections.map((section, index) => (
          <p key={`${index}-${section.slice(0, 24)}`}>
            <SummaryText text={section} onCitationClick={onCitationClick} />
          </p>
        ))}
      </div>

      <div className="ai-summary-footer">
        <span className="ai-summary-source-dot" aria-hidden="true" />
        Referensi [n] merujuk ke nomor dokumen pada hasil pencarian.
      </div>
    </section>
  );
}
