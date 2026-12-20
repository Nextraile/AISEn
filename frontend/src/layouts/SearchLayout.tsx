import { BookOpen } from "lucide-react";
import type { ReactNode, RefObject } from "react";

import AppFooter from "@/components/layout/AppFooter";

interface SearchLayoutProps {
  children: ReactNode;
  pageRef?: RefObject<HTMLElement | null>;
}

/**
 * Page chrome for the search screen: the brand header and the full-height
 * column every search section is stacked inside.
 */
export default function SearchLayout({ children, pageRef }: SearchLayoutProps) {
  return (
    <main ref={pageRef} className="search-layout">
      <header className="search-layout-header">
        <div className="search-layout-header-inner">
          <a href="/" className="search-layout-brand">
            <div className="search-layout-brand-icon">
              <BookOpen />
            </div>

            <div className="search-layout-brand-text">
              <h1 className="search-layout-brand-title">AISEn</h1>
              <p className="search-layout-brand-subtitle">
                Artificial Intelligence Search Engine
              </p>
            </div>
          </a>
        </div>
      </header>

      {children}
      <AppFooter />
    </main>
  );
}
