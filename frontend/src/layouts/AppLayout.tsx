import { BrowserRouter, Route, Routes } from "react-router";

import ApiStatusBanner from "@/components/feedback/ApiStatusBanner";
import ScrollToTop from "@/components/layout/ScrollToTop";
import SearchPage from "@/pages/SearchPage";

/**
 * Application shell: the global API banner plus the route table.
 * The banner sits outside the router so it is visible on every page.
 */
export default function AppLayout() {
  return (
    <>
      <ApiStatusBanner />
      <BrowserRouter>
        <Routes>
          <Route path="/" element={<SearchPage />} />
          <Route path="/search" element={<SearchPage />} />
        </Routes>
        <ScrollToTop />
      </BrowserRouter>
    </>
  );
}
