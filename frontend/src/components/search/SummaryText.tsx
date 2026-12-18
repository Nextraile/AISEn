import { Fragment, type ReactNode } from "react";

interface SummaryTextProps {
  text: string;
  onCitationClick: (rank: number) => void;
}

/**
 * Renders the summary's light Markdown (`**bold**`, `*italic*`) and turns every
 * `[n]` citation into a button that jumps to document `n`.
 */
export default function SummaryText({
  text,
  onCitationClick,
}: SummaryTextProps): ReactNode[] {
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
            {ranks.map((rank, rankIndex) => (
              <Fragment key={rank}>
                {rankIndex > 0 && " "}
                <button
                  type="button"
                  className="ai-summary-citation"
                  onClick={() => onCitationClick(rank)}
                  aria-label={`Buka dokumen ${rank}`}
                >
                  [{rank}]
                </button>
              </Fragment>
            ))}
          </Fragment>
        );
      }

      return <Fragment key={index}>{part}</Fragment>;
    });
}
