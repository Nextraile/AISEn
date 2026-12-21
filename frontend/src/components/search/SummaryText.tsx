import { Fragment, type ReactNode, useState } from "react";

import { toMatchPercentage } from "@/utils/number";

export interface CitationSource {
  rank: number;
  title: string;
  authors: string;
  score: number;
}

interface SummaryTextProps {
  text: string;
  onCitationClick: (rank: number) => void;
  sources?: CitationSource[];
}

/**
 * Renders the summary's light Markdown (`**bold**`, `*italic*`) and turns every
 * `[n]` citation into a button that jumps to document `n`. Hovering or focusing
 * a citation reveals a preview from the already-fetched results.
 */
export default function SummaryText({
  text,
  onCitationClick,
  sources = [],
}: SummaryTextProps): ReactNode[] {
  const [activeKey, setActiveKey] = useState<string | null>(null);

  return text
    .split(/(\*\*[^*]+\*\*|\*[^*]+\*|\[\d+(?:\s*,\s*\d+)*\])/)
    .map((part, index) => {
      if (/^\*\*[^*]+\*\*$/.test(part)) {
        return <strong key={index}>{part.slice(2, -2)}</strong>;
      }

      if (/^\*[^*]+\*$/.test(part)) {
        return <em key={index}>{part.slice(1, -1)}</em>;
      }

      const citation = /^\[(\d+(?:\s*,\s*\d+)*)\]$/.exec(part);

      if (citation) {
        const ranks = citation[1].split(",").map((rank) => Number(rank.trim()));

        return (
          <Fragment key={index}>
            {ranks.map((rank, rankIndex) => {
              const key = `${index}-${rank}`;
              const source = sources.find((item) => item.rank === rank);
              const percentage = source ? toMatchPercentage(source.score) : null;
              const previewId = `citation-preview-${key}`;

              return (
                <Fragment key={key}>
                  {rankIndex > 0 && " "}
                  <span className="ai-summary-citation-wrap">
                    <button
                      type="button"
                      className="ai-summary-citation"
                      onClick={() => onCitationClick(rank)}
                      onMouseEnter={() => setActiveKey(key)}
                      onMouseLeave={() => setActiveKey(null)}
                      onFocus={() => setActiveKey(key)}
                      onBlur={() => setActiveKey(null)}
                      onKeyDown={(event) => {
                        if (event.key === "Escape") setActiveKey(null);
                      }}
                      aria-label={`Buka dokumen ${rank}`}
                      aria-describedby={
                        source && activeKey === key ? previewId : undefined
                      }
                    >
                      [{rank}]
                    </button>
                    {source && activeKey === key && (
                      <span
                        className="ai-summary-citation-preview"
                        role="tooltip"
                        id={previewId}
                      >
                        <span className="ai-summary-citation-preview-label">
                          Dokumen #{rank}
                        </span>
                        <span className="ai-summary-citation-preview-title">
                          {source.title}
                        </span>
                        <span className="ai-summary-citation-preview-meta">
                          {source.authors}
                          {percentage !== null && ` · Kemiripan ${percentage}%`}
                        </span>
                      </span>
                    )}
                  </span>
                </Fragment>
              );
            })}
          </Fragment>
        );
      }

      return <Fragment key={index}>{part}</Fragment>;
    });
}
