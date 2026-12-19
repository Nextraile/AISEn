import { ExternalLink, FileText } from "lucide-react";

import type { JournalResource } from "@/types/search";
import { toMatchPercentage } from "@/utils/number";

interface SearchResultCardProps {
  result: JournalResource;
}

/** One journal match: title, authors, date, abstract and source link. */
export default function SearchResultCard({ result }: SearchResultCardProps) {
  const { attributes, meta } = result;
  const title = attributes.title?.trim() || "Judul tidak tersedia";
  const authors = attributes.authors?.trim() || "Penulis tidak tersedia";
  const description = attributes.abstract?.trim() || "Deskripsi tidak tersedia";
  const date = attributes.date?.trim() || "Tanggal tidak tersedia";
  const url = attributes.url?.trim();
  const hasPublicationUrl = Boolean(url && /^https?:\/\//i.test(url));
  const matchPercentage = toMatchPercentage(meta.score);

  return (
    <article className="search-result-card">
      <div className="search-result-card-header">
        <div className="search-result-card-label">
          <FileText />
          <span>Dokumen #{meta.rank}</span>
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
