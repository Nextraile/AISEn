import { useEffect, useState } from "react";
import { BookOpen, Database, X } from "lucide-react";

import { buildUrl } from "@/app";
import { config } from "@/app/config";

interface ReadyBody {
  status?: string;
  documents?: number;
  model?: string;
  llm_configured?: boolean;
  version?: string;
  uptime_s?: number | null;
  last_ingest?: { finished_at?: string; status?: string } | null;
  problems?: string[];
}

function formatUptime(seconds?: number | null): string | null {
  if (typeof seconds !== "number" || !Number.isFinite(seconds)) return null;
  const total = Math.max(0, Math.round(seconds));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  if (hours > 0) return `${hours} jam ${minutes} menit`;
  return `${minutes} menit`;
}

interface InfoRowProps {
  label: string;
  value: string;
  mono?: boolean;
}

function InfoRow({ label, value, mono = false }: InfoRowProps) {
  return (
    <div className="about-data-row">
      <dt>{label}</dt>
      <dd className={mono ? "about-data-mono" : undefined}>{value}</dd>
    </div>
  );
}

function AboutDataDialogContent({ onClose }: { onClose: () => void }) {
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [data, setData] = useState<ReadyBody | null>(null);

  useEffect(() => {
    let cancelled = false;

    fetch(buildUrl(config.apiBaseUrl, "/ready"), {
      headers: { Accept: "application/json" },
      signal: AbortSignal.timeout(5000),
    })
      .then(async (response) => {
        const body = (await response.json().catch(() => null)) as ReadyBody | null;
        if (cancelled) return;
        setData(body);
        if (!response.ok && body?.status !== "not_ready") {
          setError(`HTTP ${response.status}`);
        }
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setError(err instanceof Error ? err.message : "Tidak dapat memuat status.");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    function onKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") onClose();
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  const uptime = formatUptime(data?.uptime_s);
  const lastIngest = data?.last_ingest?.finished_at;

  return (
    <div className="about-data-overlay" role="dialog" aria-modal="true" aria-label="Tentang data">
      <button type="button" className="about-data-backdrop" aria-label="Tutup" onClick={onClose} />
      <div className="about-data-dialog">
        <div className="about-data-header">
          <div className="about-data-heading">
            <span className="about-data-heading-icon">
              <Database />
            </span>
            <div>
              <h2 className="about-data-title">Tentang data</h2>
              <p className="about-data-subtitle">Status indeks dan layanan pencarian</p>
            </div>
          </div>
          <button type="button" className="about-data-close" onClick={onClose} aria-label="Tutup">
            <X />
          </button>
        </div>

        {loading && <p className="about-data-state">Memuat status layanan...</p>}
        {!loading && error && <p className="about-data-state is-error">Status tidak dapat dimuat: {error}</p>}

        {!loading && data && (
          <>
            <section className="about-data-section">
              <h3 className="about-data-section-title">Layanan</h3>
              <dl className="about-data-rows">
                <InfoRow label="Status" value={data.status === "ok" ? "Siap" : "Belum siap"} />
                <InfoRow label="Versi API" value={data.version ?? "-"} />
                <InfoRow label="Uptime" value={uptime ?? "-"} />
                <InfoRow
                  label="Ringkasan AI"
                  value={data.llm_configured ? "Tersedia" : "Tidak dikonfigurasi"}
                />
              </dl>
            </section>

            <section className="about-data-section">
              <h3 className="about-data-section-title">Indeks</h3>
              <dl className="about-data-rows">
                <InfoRow
                  label="Dokumen terindeks"
                  value={
                    typeof data.documents === "number"
                      ? data.documents.toLocaleString("id-ID")
                      : "-"
                  }
                />
                <InfoRow label="Model embedding" value={data.model ?? "-"} mono />
                <InfoRow label="Ingest terakhir" value={lastIngest ?? "-"} />
              </dl>
            </section>
          </>
        )}

        {data?.problems && data.problems.length > 0 && (
          <div className="about-data-problems">
            <p className="about-data-problems-title">Catatan</p>
            <ul>{data.problems.map((p) => <li key={p}>{p}</li>)}</ul>
          </div>
        )}

        <div className="about-data-footer">
          <BookOpen />
          <p>
            Ringkasan AI dapat keliru. Selalu verifikasi informasi ke publikasi asli.
          </p>
        </div>
      </div>
    </div>
  );
}

export default function AboutDataDialog({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  if (!open) return null;
  return <AboutDataDialogContent onClose={onClose} />;
}
