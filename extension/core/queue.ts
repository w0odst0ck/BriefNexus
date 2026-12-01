import { retryDelay } from './backoff.ts';
import type { Downloader, MediaRef, QueueItem, QueueState } from './types.ts';

export const MAX_ATTEMPTS = 3;

export function enqueue(
  state: QueueState,
  refs: MediaRef[],
  source: string,
  dl: Downloader,
  now: number = Date.now(),
): QueueState {
  const seen = new Set(state.seen);
  const abandoned = new Set(state.failed);
  const queued = new Set(state.items.map((i) => i.id));
  const items = [...state.items];

  for (const ref of refs) {
    if (!ref.id || seen.has(ref.id) || abandoned.has(ref.id) || queued.has(ref.id)) continue;
    if (!dl.canHandle(ref.rawUrl)) continue;

    const finalUrl = dl.toFinalUrl(ref.rawUrl);
    if (!finalUrl) continue;

    const filename = dl.filename(ref.rawUrl);
    if (!filename) continue;

    items.push({
      id: ref.id,
      url: finalUrl,
      filename,
      source,
      addedAt: now,
      attempts: 0,
      nextAttemptAt: 0,
      lastDownloadId: null,
    });
    queued.add(ref.id);
  }

  return { ...state, items };
}

export function dequeue(state: QueueState, ids: string[]): QueueState {
  if (ids.length === 0) return state;
  const drop = new Set(ids);
  return { ...state, items: state.items.filter((i) => !drop.has(i.id)) };
}

export function head(state: QueueState): QueueItem | null {
  return state.items[0] ?? null;
}

export function nextReady(state: QueueState, now: number = Date.now()): QueueItem | null {
  for (const item of state.items) {
    if (item.nextAttemptAt <= now) return item;
  }
  return null;
}

export function succeed(state: QueueState, id: string): QueueState {
  const present = state.items.some((i) => i.id === id);
  const failed = state.failed.includes(id);
  if (!present && !failed) return state;

  return {
    ...state,
    items: state.items.filter((i) => i.id !== id),
    failed: state.failed.filter((f) => f !== id),
    seen: state.seen.includes(id) ? state.seen : [...state.seen, id],
    failureStreak: 0,
    lastError: null,
  };
}

export function clearAttempt(state: QueueState, id: string): QueueState {
  if (!state.items.some((i) => i.id === id)) return state;
  const items = state.items.map((item) =>
    item.id === id ? { ...item, lastDownloadId: null, nextAttemptAt: 0 } : item,
  );
  return { ...state, items };
}

export function pruneFailed(
  state: QueueState,
  ttlMs: number,
  now: number = Date.now(),
): QueueState {
  const kept = state.failed.filter((id) => {
    const item = state.failedAt[id];
    return typeof item === 'number' && now - item < ttlMs;
  });
  if (kept.length === state.failed.length) return state;

  const failedAt: Record<string, number> = {};
  for (const id of kept) failedAt[id] = state.failedAt[id]!;
  return { ...state, failed: kept, failedAt };
}

export function fail(
  state: QueueState,
  id: string,
  maxStreak: number,
  now: number = Date.now(),
): QueueState {
  const current = state.items.find((i) => i.id === id);
  if (!current) return state;

  const attempts = current.attempts + 1;

  if (attempts < MAX_ATTEMPTS) {
    const items = state.items.map((item) =>
      item.id === id
        ? {
            ...item,
            attempts,
            nextAttemptAt: now + retryDelay(attempts),
            lastDownloadId: null,
          }
        : item,
    );
    return { ...state, items };
  }

  const items = state.items.filter((i) => i.id !== id);
  const failed = state.failed.includes(id) ? state.failed : [...state.failed, id];
  const failureStreak = state.failureStreak + 1;
  return {
    ...state,
    items,
    failed,
    failedAt: { ...state.failedAt, [id]: now },
    failureStreak,
    paused: failureStreak >= maxStreak ? true : state.paused,
  };
}

export function markAttempt(state: QueueState, id: string, downloadId: number): QueueState {
  const present = state.items.some((i) => i.id === id);
  if (!present) return state;

  const items = state.items.map((item) =>
    item.id === id ? { ...item, lastDownloadId: downloadId, nextAttemptAt: 0 } : item,
  );
  return { ...state, items };
}

export function recover(state: QueueState, id: string, reason: string): QueueState {
  if (!state.items.some((i) => i.id === id)) return state;
  return { ...state, items: state.items.filter((i) => i.id !== id), lastError: reason };
}

export function pause(state: QueueState, paused: boolean): QueueState {
  return { ...state, paused, failureStreak: paused ? state.failureStreak : 0 };
}

export function recordError(state: QueueState, message: string): QueueState {
  return { ...state, lastError: message };
}