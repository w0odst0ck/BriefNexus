import { buildFilename, isAllowedUrl, isSafeId } from '../../core/guard.ts';
import type { Downloader, MediaRef } from '../../core/types.ts';

const HOST = 'pbs.twimg.com';
const PATH = '/media/';

const EXT_BY_FORMAT: Record<string, string> = {
  jpg: 'jpg',
  jpeg: 'jpg',
  png: 'png',
  webp: 'webp',
  gif: 'gif',
};

function parse(raw: string): URL | null {
  try {
    const url = new URL(raw);
    if (url.protocol !== 'https:') return null;
    if (url.hostname !== HOST || !url.pathname.startsWith(PATH)) return null;
    return url;
  } catch {
    return null;
  }
}

export function mediaIdFromUrl(raw: string): string | null {
  const url = parse(raw);
  if (!url) return null;
  const id = url.pathname.slice(PATH.length).replace(/\.[a-z0-9]{2,5}$/i, '');
  return isSafeId(id) ? id : null;
}

export function toOrigUrl(raw: string): string | null {
  const url = parse(raw);
  if (!url) return null;
  if (!mediaIdFromUrl(raw)) return null;
  url.searchParams.set('name', 'orig');
  return url.toString();
}

export const xDownloader: Downloader = {
  name: 'x',

  canHandle(raw: string): boolean {
    return isAllowedUrl(raw, HOST, PATH);
  },

  toFinalUrl(raw: string): string | null {
    return toOrigUrl(raw);
  },

  filename(raw: string): string | null {
    const url = parse(raw);
    if (!url) return null;
    const id = mediaIdFromUrl(raw);
    if (!id) return null;
    const format = (url.searchParams.get('format') ?? 'jpg').toLowerCase();
    const ext = EXT_BY_FORMAT[format];
    if (!ext) return null;
    return buildFilename(id, ext);
  },
};

export function collectMediaFromArticle(article: Element): MediaRef[] {
  const refs: MediaRef[] = [];
  const seen = new Set<string>();

  for (const img of article.querySelectorAll('img[src]')) {
    if (img.closest('article') !== article) continue;

    const candidates = [(img as HTMLImageElement).currentSrc, (img as HTMLImageElement).src];
    for (const raw of candidates) {
      if (!raw) continue;
      const id = mediaIdFromUrl(raw);
      if (!id || seen.has(id)) continue;
      seen.add(id);
      refs.push({ id, rawUrl: raw });
      break;
    }
  }

  return refs;
}