const SAFE_ID = /^[A-Za-z0-9_-]{1,128}$/;

export function isSafeId(id: string): boolean {
  return SAFE_ID.test(id);
}

export function isAllowedUrl(url: string, host: string, pathPrefix: string): boolean {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return false;
  }
  return parsed.protocol === 'https:' && parsed.hostname === host && parsed.pathname.startsWith(pathPrefix);
}

export function buildFilename(id: string, ext: string): string | null {
  if (!isSafeId(id)) return null;
  if (!/^[a-z0-9]{2,5}$/.test(ext)) return null;
  return `${id}.${ext}`;
}