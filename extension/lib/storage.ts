import { browser } from 'wxt/browser';

import { emptyState, type QueueItem, type QueueState } from '../core/types.ts';
import { ENABLED_KEY, MAX_FAILURE_STREAK, SETTINGS_KEY, STORAGE_KEY } from '../core/constants.ts';
import { isSafeId } from '../core/guard.ts';
import { DEFAULT_SETTINGS, sanitizeSettings, type Settings } from '../core/settings.ts';

const SAFE_FILENAME = /^[A-Za-z0-9_-]{1,128}\.[a-z0-9]{2,5}$/;

function isHttpsUrl(value: string): boolean {
  try {
    return new URL(value).protocol === 'https:';
  } catch {
    return false;
  }
}

function asCount(value: unknown): number {
  if (typeof value !== 'number' || !Number.isFinite(value)) return 0;
  return Math.max(0, Math.floor(value));
}

function asTimestamp(value: unknown): number {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return 0;
  return value;
}

function asDownloadId(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function isItem(value: unknown): value is QueueItem {
  if (typeof value !== 'object' || value === null) return false;
  const it = value as Record<string, unknown>;
  return (
    typeof it.id === 'string' &&
    isSafeId(it.id) &&
    typeof it.url === 'string' &&
    isHttpsUrl(it.url) &&
    typeof it.filename === 'string' &&
    SAFE_FILENAME.test(it.filename) &&
    typeof it.source === 'string' &&
    typeof it.addedAt === 'number' &&
    Number.isFinite(it.addedAt)
  );
}

function sanitizeFailedAt(raw: unknown): Record<string, number> {
  if (typeof raw !== 'object' || raw === null) return {};
  const out: Record<string, number> = {};
  for (const [key, value] of Object.entries(raw as Record<string, unknown>)) {
    if (!isSafeId(key)) continue;
    if (typeof value !== 'number' || !Number.isFinite(value)) continue;
    out[key] = value;
  }
  return out;
}

export function sanitizeState(raw: unknown): QueueState {
  const base = emptyState();
  if (typeof raw !== 'object' || raw === null) return base;

  const obj = raw as Record<string, unknown>;
  const seen = Array.isArray(obj.seen)
    ? obj.seen.filter((s): s is string => typeof s === 'string' && isSafeId(s))
    : [];

  const items: QueueItem[] = [];
  const itemIds = new Set<string>();
  if (Array.isArray(obj.items)) {
    for (const candidate of obj.items) {
      if (!isItem(candidate)) continue;
      if (itemIds.has(candidate.id)) continue;
      itemIds.add(candidate.id);
      items.push({
        id: candidate.id,
        url: candidate.url,
        filename: candidate.filename,
        source: candidate.source,
        addedAt: candidate.addedAt,
        attempts: asCount(candidate.attempts),
        nextAttemptAt: asTimestamp(candidate.nextAttemptAt),
        lastDownloadId: asDownloadId(candidate.lastDownloadId),
      });
    }
  }

  const failed: string[] = [];
  const failedIds = new Set<string>();
  if (Array.isArray(obj.failed)) {
    for (const candidate of obj.failed) {
      if (typeof candidate !== 'string' || !isSafeId(candidate)) continue;
      if (failedIds.has(candidate)) continue;
      failedIds.add(candidate);
      failed.push(candidate);
    }
  }

  const rawStreak = typeof obj.failureStreak === 'number' ? obj.failureStreak : 0;
  const failureStreak = Number.isFinite(rawStreak)
    ? Math.min(Math.max(0, Math.floor(rawStreak)), MAX_FAILURE_STREAK)
    : 0;

  return {
    items,
    seen,
    failed,
    paused: obj.paused === true,
    failureStreak,
    failedAt: sanitizeFailedAt(obj.failedAt),
    lastError: typeof obj.lastError === 'string' ? obj.lastError.slice(0, 300) : null,
  };
}

export async function loadState(): Promise<QueueState | null> {
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      const got = await browser.storage.local.get(STORAGE_KEY);
      return sanitizeState(got[STORAGE_KEY]);
    } catch {
      await new Promise((resolve) => setTimeout(resolve, 120 * (attempt + 1)));
    }
  }
  return null;
}

export async function saveState(state: QueueState): Promise<boolean> {
  try {
    await browser.storage.local.set({ [STORAGE_KEY]: state });
    return true;
  } catch {
    return false;
  }
}

export async function isEnabled(): Promise<boolean> {
  try {
    const got = await browser.storage.local.get(ENABLED_KEY);
    return got[ENABLED_KEY] === true;
  } catch {
    return false;
  }
}

export async function setEnabled(enabled: boolean): Promise<boolean> {
  try {
    await browser.storage.local.set({ [ENABLED_KEY]: enabled });
    return true;
  } catch {
    return false;
  }
}

export async function loadSettings(): Promise<Settings> {
  try {
    const got = await browser.storage.local.get(SETTINGS_KEY);
    return sanitizeSettings(got[SETTINGS_KEY]);
  } catch {
    return DEFAULT_SETTINGS;
  }
}

export async function saveSettings(settings: Settings): Promise<boolean> {
  try {
    await browser.storage.local.set({ [SETTINGS_KEY]: sanitizeSettings(settings) });
    return true;
  } catch {
    return false;
  }
}