export function getDomain(url: string): string | null {
  const trimmed = url.trim();
  if (!trimmed) return null;
  try {
    return new URL(trimmed).hostname.replace(/^www\./, "");
  } catch {
    return null;
  }
}

export function formatCitation(attrs: {
  authors?: string;
  title?: string;
  date?: string;
  url?: string;
}): string {
  const authors = attrs.authors?.trim();
  const title = attrs.title?.trim();
  const date = attrs.date?.trim();
  const year = date?.match(/^(\d{4})/)?.[1];
  const url = attrs.url?.trim();

  const parts: string[] = [];
  if (authors) parts.push(authors.endsWith(".") ? authors : `${authors}.`);
  if (year) parts.push(`(${year}).`);
  if (title) parts.push(title.endsWith(".") ? title : `${title}.`);
  if (url) parts.push(url);
  return parts.join(" ").trim();
}

export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    try {
      const area = document.createElement("textarea");
      area.value = text;
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(area);
      return ok;
    } catch {
      return false;
    }
  }
}
