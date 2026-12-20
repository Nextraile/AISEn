import { Copy, ExternalLink, FileText, Link2 } from "lucide-react";
import { useState } from "react";

import type { JournalResource } from "@/types/search";
import { copyText, formatCitation, getDomain } from "@/utils/format";
import { highlightQuery } from "@/utils/highlight";
import { toMatchPercentage } from "@/utils/number";

interface LegacyResult {
  peringkat?: number;
  skor?: number;
  judul?: string;
  penulis?: string;
  deskripsi?: string;
  description?: string;
  url?: string;
  date?: string;
}

interface SearchResultCardProps {
  // Accept both current JSON:API resource and legacy flat shape during migration.
  result: JournalResource | LegacyResult;
  query: string;
}

function pick(result: JournalResource | LegacyResult) {
  const maybeResource = result as Partial<JournalResource>;
  const attrs = maybeResource.attributes;
  const meta = maybeResource.meta;
  const legacy = result as LegacyResult;
  return {
    rank: meta?.rank ?? legacy.peringkat,
    score: meta?.score ?? legacy.skor,
    title: attrs?.title ?? legacy.judul,
    authors: attrs?.authors ?? legacy.penulis,
    abstract: attrs?.abstract ?? legacy.deskripsi ?? legacy.description,
    date: attrs?.date ?? legacy.date,
    url: attrs?.url ?? legacy.url,
  };
}

/** One journal match: title, authors, date, abstract and source link. */
export default function SearchResultCard({ result, query }: SearchResultCardProps) {
  const p = pick(result);
  const title = p.title?.trim() || "Judul tidak tersedia";
  const authors = p.authors?.trim() || "Penulis tidak tersedia";
  const abstract = p.abstract?.trim() || "Abstrak tidak tersedia";
  const date = p.date?.trim() || "Tanggal tidak tersedia";
  const url = p.url?.trim() || "";
  const hasPublicationUrl = Boolean(url && /^https?:\/\//i.test(url));
  const matchPercentage = typeof p.score === "number" ? toMatchPercentage(p.score) : null;
  const domain = getDomain(url);
  const [expanded, setExpanded] = useState(false);
  const [copied, setCopied] = useState<"link" | "citation" | null>(null);

  const canExpand = abstract.length > 260;

  async function handleCopy(kind: "link" | "citation") {
    const text = kind === "link" ? url : formatCitation({ authors, title, date, url });
    if (!text) return;
    const ok = await copyText(text);
    if (!ok) return;
    setCopied(kind);
    window.setTimeout(() => setCopied((current) => (current === kind ? null : current)), 1800);
  }

  return (
    <article className="search-result-card">
      <div className="search-result-card-header">
        <div className="search-result-card-label">
          <FileText />
          <span>Dokumen #{p.rank ?? "-"}</span>
          {domain && <span className="search-result-card-domain">{domain}</span>}
        </div>

        {matchPercentage !== null && (
          <span className="search-result-card-score">
            Kemiripan {matchPercentage}%
          </span>
        )}
      </div>

      <h2 className="search-result-card-title">{highlightQuery(title, query)}</h2>

      <div className="search-result-card-meta">
        <span>{authors}</span>
        <span className="search-result-card-meta-separator" aria-hidden="true">•</span>
        <span>{date}</span>
      </div>

      <p className={`search-result-card-description ${expanded ? "is-expanded" : ""}`}>
        {highlightQuery(abstract, query)}
      </p>
      {canExpand && (
        <button
          type="button"
          className="search-result-card-toggle"
          aria-expanded={expanded}
          onClick={() => setExpanded((value) => !value)}
        >
          {expanded ? "Sembunyikan" : "Tampilkan selengkapnya"}
        </button>
      )}

      <div className="search-result-card-footer">
        <div className="search-result-card-actions">
          {hasPublicationUrl ? (
            <a
              href={url}
              target="_blank"
              rel="noopener noreferrer"
              className="search-result-card-link"
            >
              Buka publikasi
              <ExternalLink />
            </a>
          ) : (
            <span className="search-result-card-link-missing">
              URL publikasi tidak tersedia
            </span>
          )}

          {hasPublicationUrl && (
            <button
              type="button"
              className="search-result-card-action"
              onClick={() => void handleCopy("link")}
            >
              <Link2 />
              {copied === "link" ? "Tersalin" : "Salin tautan"}
            </button>
          )}

          <button
            type="button"
            className="search-result-card-action"
            onClick={() => void handleCopy("citation")}
          >
            <Copy />
            {copied === "citation" ? "Tersalin" : "Salin sitasi"}
          </button>
        </div>
      </div>
    </article>
  );
}
