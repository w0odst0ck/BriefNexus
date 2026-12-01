import type { Downloader, MediaRef, QueueItem, QueueState } from './types.ts';

export function enqueue(
  state: QueueState,
  refs: MediaRef[],
  source: string,
  dl: Downloader,
  now: number = Date.now(),
): QueueState {
  const seen = new Set(state.seen);
  const queued = new Set(state.items.map((i) => i.id));
  const items = [...state.items];

  for (const ref of refs) {
    if (!ref.id || seen.has(ref.id) || queued.has(ref.id)) continue;
    if (!dl.canHandle(ref.rawUrl)) continue;

    const finalUrl = dl.toFinalUrl(ref.rawUrl);
    if (!finalUrl) continue;

    const filename = dl.filename(ref.rawUrl);
    if (!filename) continue;

    items.push({ id: ref.id, url: finalUrl, filename, source, addedAt: now });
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

export function succeed(state: QueueState, id: string): QueueState {
  if (!state.items.some((i) => i.id === id)) return state;
  const items = state.items.filter((i) => i.id !== id);
  return { ...state, items, seen: [...state.seen, id], failureStreak: 0, lastError: null };
}

export function fail(state: QueueState, id: string, maxStreak: number): QueueState {
  const present = state.items.some((i) => i.id === id);
  if (!present) return state;

  const items = state.items.filter((i) => i.id !== id);
  const failureStreak = state.failureStreak + 1;
  return {
    ...state,
    items,
    failureStreak,
    paused: failureStreak >= maxStreak ? true : state.paused,
  };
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