export interface MediaRef {
  id: string;
  rawUrl: string;
}

export interface Downloader {
  name: string;
  canHandle(url: string): boolean;
  toFinalUrl(url: string): string | null;
  filename(rawUrl: string): string | null;
}

export interface QueueItem {
  id: string;
  url: string;
  filename: string;
  source: string;
  addedAt: number;
  attempts: number;
  nextAttemptAt: number;
  lastDownloadId: number | null;
}

export interface QueueState {
  items: QueueItem[];
  seen: string[];
  failed: string[];
  failedAt: Record<string, number>;
  paused: boolean;
  failureStreak: number;
  lastError: string | null;
}

export function emptyState(): QueueState {
  return { items: [], seen: [], failed: [], failedAt: {}, paused: false, failureStreak: 0, lastError: null };
}