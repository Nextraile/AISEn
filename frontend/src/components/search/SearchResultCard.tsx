import { ExternalLink, FileText } from "lucide-react";

import type { SearchResult } from "@/types/search";
import { toMatchPercentage } from "@/utils/number";

interface SearchResultCardProps {
  result: SearchResult;
}

/** One journal match: title, authors, date, abstract and source link. */
export default function SearchResultCard({ result }: SearchResultCardProps) {
  const title = result.judul?.trim() || "Judul tidak tersedia";
  const authors = result.penulis?.trim() || "Penulis tidak tersedia";
  const description = result.deskripsi?.trim() || "Deskripsi tidak tersedia";
  const date = result.date?.trim() || "Tanggal tidak tersedia";
  const url = result.url?.trim();
  const hasPublicationUrl = Boolean(url && /^https?:\/\//i.test(url));
  const matchPercentage = toMatchPercentage(result.skor);

  return (
    <article className="search-result-card">
      <div className="search-result-card-header">
        <div className="search-result-card-label">
          <FileText />
          <span>Dokumen #{result.peringkat}</span>
        </div>

        {matchPercentage !== null && (
          <span className="search-result-card-score">
            Kecocokan {matchPercentage}%
          </span>
        )}
      </div>

      <h2 className="search-result-card-title">{title}</h2>

      <div className="search-result-card-meta">
        <span>{authors}</span>
        <span className="search-result-card-meta-separator">•</span>
        <span>{date}</span>
      </div>

      <p className="search-result-card-description">{description}</p>

      <div className="search-result-card-footer">
        {hasPublicationUrl ? (
          <a
            href={url}
            target="_blank"
            rel="noopener noreferrer"
            className="search-result-card-link"
          >
            Baca publikasi
            <ExternalLink />
          </a>
        ) : (
          <span className="search-result-card-link-missing">
            URL publikasi tidak tersedia
          </span>
        )}
      </div>
    </article>
  );
}
