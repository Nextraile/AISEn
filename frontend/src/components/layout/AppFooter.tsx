import { BookOpen, Database, ExternalLink } from "lucide-react";
import { useState } from "react";

import AboutDataDialog from "@/components/feedback/AboutDataDialog";

export default function AppFooter() {
  const [aboutOpen, setAboutOpen] = useState(false);

  return (
    <footer className="app-footer">
      <div className="app-footer-inner">
        <div className="app-footer-brand">
          <span className="app-footer-mark" aria-hidden="true">
            <BookOpen />
          </span>
          <div className="app-footer-brand-text">
            <span className="app-footer-title">AISEn</span>
            <p className="app-footer-tagline">
              Pencarian semantik publikasi penelitian Universitas Diponegoro.
            </p>
          </div>
        </div>

        <nav className="app-footer-links" aria-label="Tautan footer">
          <a
            className="app-footer-link"
            href="https://eprints2.undip.ac.id/"
            target="_blank"
            rel="noopener noreferrer"
          >
            Sumber data
            <ExternalLink />
          </a>
          <button
            type="button"
            className="app-footer-link"
            onClick={() => setAboutOpen(true)}
          >
            <Database />
            Tentang data
          </button>
        </nav>
      </div>

      <div className="app-footer-bottom">
        <p>© 2026 AISEn · Dibuat untuk eksplorasi penelitian Undip.</p>
        <p>Ringkasan AI dapat keliru; verifikasi ke publikasi asli.</p>
      </div>

      <AboutDataDialog open={aboutOpen} onClose={() => setAboutOpen(false)} />
    </footer>
  );
}
