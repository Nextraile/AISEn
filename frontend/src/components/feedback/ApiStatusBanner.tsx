import { useApiStatus } from "@/hooks/useApiStatus";

/**
 * Global banner shown while `/ready` cannot be reached.
 * Renders nothing once the API answers.
 */
export default function ApiStatusBanner() {
  const { status, detail } = useApiStatus();

  if (status !== "down") {
    return null;
  }

  return (
    <div className="api-status-banner" role="alert">
      <span className="api-status-banner-title">API tidak terjangkau.</span>
      <span>
        Pencarian tidak akan berfungsi sampai layanan tersedia kembali. Halaman
        ini mencoba lagi secara otomatis setiap 30 detik.
      </span>
      {detail && <span className="api-status-banner-detail">{detail}</span>}
    </div>
  );
}
