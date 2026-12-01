import type { Downloader, MediaRef } from '../core/types.ts';
import { collectMediaFromArticle, xDownloader } from './x/index.ts';

export interface Trigger {
  name: string;
  observe(handlers: {
    onAdd: (refs: MediaRef[]) => void;
    onRemove: (ids: string[]) => void;
  }): () => void;
}

export interface SourceEntry {
  downloader: Downloader;
  trigger?: Trigger;
}

function mediaOf(node: Element): MediaRef[] {
  const article = node.closest('article');
  if (!article) return [];
  return collectMediaFromArticle(article);
}

const xTrigger: Trigger = {
  name: 'x',

  observe({ onAdd, onRemove }) {
    const handler = (event: Event) => {
      const target = event.target;
      if (!(target instanceof Element)) return;

      const like = target.closest('[data-testid="like"]');
      if (like) {
        const refs = mediaOf(like);
        if (refs.length > 0) onAdd(refs);
        return;
      }

      const unlike = target.closest('[data-testid="unlike"]');
      if (unlike) {
        onRemove(mediaOf(unlike).map((r) => r.id));
      }
    };

    document.addEventListener('click', handler, true);
    return () => document.removeEventListener('click', handler, true);
  },
};

export const SOURCES: Record<string, SourceEntry> = {
  x: { downloader: xDownloader, trigger: xTrigger },
};

export function downloaderFor(source: string): Downloader | null {
  return SOURCES[source]?.downloader ?? null;
}

export function triggerFor(source: string): Trigger | null {
  return SOURCES[source]?.trigger ?? null;
}