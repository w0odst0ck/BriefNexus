import { defineBackground } from 'wxt/utils/define-background';
import { browser } from 'wxt/browser';

import { jitterDelay } from '../core/backoff.ts';
import {
  ALARM_DELAY,
  ALARM_TICK,
  JITTER_MAX_MS,
  JITTER_MIN_MS,
  MAX_FAILURE_STREAK,
  FAILED_TTL_MS,
  SWEEP_RETRY_MS,
  TICK_MINUTES,
  type Msg,
} from '../core/constants.ts';
import { normalizeDir } from '../core/settings.ts';
import {
  clearAttempt,
  dequeue,
  enqueue,
  fail,
  markAttempt,
  nextReady,
  pause,
  pruneFailed,
  recordError,
  succeed,
} from '../core/queue.ts';
import type { QueueState } from '../core/types.ts';
import { isEnabled, loadSettings, loadState, saveSettings, saveState, setEnabled } from '../lib/storage.ts';
import { downloaderFor } from '../sources/index.ts';

let chain: Promise<unknown> = Promise.resolve();

function serialize<T>(task: () => Promise<T>): Promise<T> {
  const run = chain.catch(() => undefined).then(task);
  chain = run.catch(() => undefined);
  return run;
}

async function renderBadge(state: QueueState): Promise<void> {
  const text = state.paused ? '!' : state.items.length > 0 ? String(state.items.length) : '';
  try {
    await browser.action.setBadgeText({ text });
    await browser.action.setBadgeBackgroundColor({ color: state.paused ? '#d93025' : '#1d9bf0' });
  } catch {
    // Badge is cosmetic.
  }
}

async function notifyPaused(message: string): Promise<void> {
  try {
    await browser.notifications.create({
      type: 'basic',
      iconUrl: browser.runtime.getURL('/icon/128.png'),
      title: 'X Media Grab paused',
      message,
    });
  } catch {
    // Notifications may be blocked; the badge still signals the pause.
  }
}

async function scheduleDelay(when: number): Promise<void> {
  try {
    await browser.alarms.create(ALARM_DELAY, { when });
  } catch {
    // The tick alarm re-arms the next attempt.
  }
}

async function ensureTickAlarm(): Promise<void> {
  try {
    const existing = await browser.alarms.get(ALARM_TICK);
    if (!existing) {
      await browser.alarms.create(ALARM_TICK, { periodInMinutes: TICK_MINUTES });
    }
  } catch {
    // Alarms unavailable.
  }
}

async function scheduleNext(): Promise<void> {
  await scheduleDelay(Date.now() + jitterDelay(JITTER_MIN_MS, JITTER_MAX_MS));
}

async function scheduleRetry(): Promise<void> {
  await scheduleDelay(Date.now() + SWEEP_RETRY_MS);
}

interface Resolved {
  itemId: string;
  state: 'in_progress' | 'complete' | 'interrupted' | 'missing';
  downloadId: number;
}

async function resolveDownloads(state: QueueState): Promise<Resolved[]> {
  const resolved: Resolved[] = [];

  for (const item of state.items) {
    if (item.lastDownloadId === null) continue;

    try {
      const [record] = await browser.downloads.search({ id: item.lastDownloadId });
      if (!record) {
        resolved.push({ itemId: item.id, state: 'missing', downloadId: item.lastDownloadId });
        continue;
      }

      const downloadState: Resolved['state'] =
        record.state === 'complete'
          ? 'complete'
          : record.state === 'in_progress'
            ? 'in_progress'
            : 'interrupted';
      resolved.push({ itemId: item.id, state: downloadState, downloadId: item.lastDownloadId });
    } catch {
      // A later sweep retries the lookup for this item.
    }
  }

  return resolved;
}

async function applyFailure(itemId: string, reason: string): Promise<void> {
  const state = await loadState();
  if (!state) {
    await scheduleRetry();
    return;
  }

  const next = recordError(fail(state, itemId, MAX_FAILURE_STREAK), reason);
  if (!(await saveState(next))) {
    await scheduleRetry();
    return;
  }

  await renderBadge(next);

  if (next.paused) {
    await notifyPaused(`${MAX_FAILURE_STREAK} consecutive failures. Last: ${reason}`);
    return;
  }

  await scheduleNext();
}

async function reconcile(): Promise<{ running: boolean; settled: boolean }> {
  const loaded = await loadState();
  if (!loaded) return { running: false, settled: false };

  const state = pruneFailed(loaded, FAILED_TTL_MS);

  const resolved = await resolveDownloads(state);
  const byId = new Map(resolved.map((r) => [r.itemId, r]));
  let next = state;
  let changed = false;
  let running = false;
  let settled = false;

  for (const item of state.items) {
    const record = byId.get(item.id);
    if (!record) continue;

    if (record.state === 'in_progress') {
      running = true;
      continue;
    }

    if (record.state === 'complete') {
      const applied = succeed(next, item.id);
      if (applied === next) continue;
      next = applied;
      settled = true;
    } else if (record.state === 'missing') {
      next = clearAttempt(next, item.id);
      settled = true;
    } else {
      next = recordError(fail(next, item.id, MAX_FAILURE_STREAK), 'download interrupted');
      settled = true;
    }
    changed = true;
  }

  if (changed && (await saveState(next))) {
    await renderBadge(next);
    if (next.paused) {
      await notifyPaused(`${MAX_FAILURE_STREAK} consecutive failures. Downloads stopped.`);
    }
  }

  return { running, settled };
}

async function downloadOne(): Promise<void> {
  if (!(await isEnabled())) return;

  const { running } = await reconcile();
  if (running) return;

  const state = await loadState();
  if (!state) {
    await scheduleRetry();
    return;
  }
  if (state.paused || state.items.length === 0) {
    await renderBadge(state);
    return;
  }

  const item = nextReady(state);
  if (!item) {
    const nextAt = state.items.reduce((min, queued) => Math.min(min, queued.nextAttemptAt), Infinity);
    if (Number.isFinite(nextAt)) await scheduleDelay(Math.max(Date.now(), nextAt));
    return;
  }

  const dl = downloaderFor(item.source);
  if (!dl) {
    await applyFailure(item.id, `unknown source: ${item.source}`);
    return;
  }

  let finalUrl: string | null = null;
  try {
    finalUrl = dl.toFinalUrl(item.url);
    if (!finalUrl || !dl.canHandle(finalUrl)) {
      await applyFailure(item.id, 'url rejected by guard');
      return;
    }
  } catch (error) {
    await applyFailure(item.id, error instanceof Error ? error.message : 'url normalization failed');
    return;
  }

  const settings = await loadSettings();

  let downloadId: number;
  try {
    downloadId = await browser.downloads.download({
      url: finalUrl,
      filename: `${settings.downloadDir}${item.filename}`,
      conflictAction: 'uniquify',
      saveAs: false,
    });
  } catch (error) {
    await applyFailure(item.id, error instanceof Error ? error.message : 'download failed');
    return;
  }

  let saved = await saveState(markAttempt(state, item.id, downloadId));
  for (let retry = 0; !saved && retry < 3; retry++) {
    await new Promise((resolve) => setTimeout(resolve, 150 * (retry + 1)));
    const fresh = await loadState();
    if (!fresh) continue;
    saved = await saveState(markAttempt(fresh, item.id, downloadId));
  }

  if (!saved) {
    // Without the download id the finished download cannot be matched back to
    // this item, so abandon the attempt instead of downloading it twice later.
    await applyFailure(item.id, 'could not record the download');
    return;
  }

  await confirmStarted(item.id, downloadId);
}

async function confirmStarted(itemId: string, downloadId: number): Promise<void> {
  for (let attempt = 0; attempt < 5; attempt++) {
    try {
      const [record] = await browser.downloads.search({ id: downloadId });
      if (record) {
        if (record.state === 'in_progress') return;
        await reconcile();
        return;
      }
    } catch {
      // Fall through to the backoff below.
    }
    await new Promise((resolve) => setTimeout(resolve, 200 * (attempt + 1)));
  }
  await applyFailure(itemId, 'download did not start');
}

async function enqueueRefs(refs: { id: string; rawUrl: string }[]): Promise<number | null> {
  const dl = downloaderFor('x');
  if (!dl) return null;

  const state = await loadState();
  if (!state) return null;

  const next = enqueue(state, refs, 'x', dl);
  if (!(await saveState(next))) return null;

  await renderBadge(next);
  return next.items.length;
}

async function respond(sendResponse: (value: unknown) => void, value: unknown): Promise<void> {
  try {
    sendResponse(value);
  } catch {
    // The popup closed before the reply was delivered.
  }
}

export default defineBackground(() => {
  browser.runtime.onInstalled.addListener(() => {
    void ensureTickAlarm();
  });

  browser.runtime.onStartup.addListener(() => {
    void ensureTickAlarm();
  });

  browser.alarms.onAlarm.addListener((alarm) => {
    void serialize(async () => {
      await ensureTickAlarm();

      if (alarm.name === ALARM_DELAY) {
        await downloadOne();
        return;
      }

      if (alarm.name === ALARM_TICK) {
        await downloadOne();

        const state = await loadState();
        if (!state) return;
        await renderBadge(state);

        if (state.paused || state.items.length === 0) return;
        const { running } = await reconcile();
        if (running) return;
        await scheduleNext();
      }
    });
  });

  browser.downloads.onChanged.addListener((delta) => {
    const current = delta.state?.current;
    if (current !== 'complete' && current !== 'interrupted') return;

    void serialize(async () => {
      const state = await loadState();
      if (!state) return;
      if (!state.items.some((item) => item.lastDownloadId === delta.id)) return;
      await reconcile();
    });
  });

  browser.runtime.onMessage.addListener((message: Msg, _sender, sendResponse) => {
    void serialize(async () => {
      try {
        if (message.type === 'enqueue') {
          if (!(await isEnabled())) {
            await respond(sendResponse, { ok: false, reason: 'disabled' });
            return;
          }
          const refs = message.refs.filter(
            (r) => typeof r?.id === 'string' && typeof r?.rawUrl === 'string',
          );
          const queued = await enqueueRefs(refs);
          await respond(
            sendResponse,
            queued === null ? { ok: false, reason: 'storage write failed' } : { ok: true, queued },
          );
          return;
        }

        if (message.type === 'remove') {
          const state = await loadState();
          if (!state) {
            await respond(sendResponse, { ok: false, reason: 'storage read failed' });
            return;
          }
          const next = dequeue(state, message.ids);
          const saved = await saveState(next);
          if (saved) await renderBadge(next);
          await respond(
            sendResponse,
            saved
              ? { ok: true, queued: next.items.length }
              : { ok: false, reason: 'storage write failed' },
          );
          return;
        }

        if (message.type === 'state') {
          const state = await loadState();
          if (!state) {
            await respond(sendResponse, { ok: false, reason: 'storage read failed' });
            return;
          }
          await respond(sendResponse, {
            ok: true,
            state,
            enabled: await isEnabled(),
            settings: await loadSettings(),
          });
          return;
        }

        if (message.type === 'setDir') {
          const dir = normalizeDir(message.dir);
          if (dir === null) {
            await respond(sendResponse, { ok: false, reason: 'invalid directory' });
            return;
          }
          const saved = await saveSettings({ downloadDir: dir });
          await respond(
            sendResponse,
            saved ? { ok: true } : { ok: false, reason: 'storage write failed' },
          );
          return;
        }

        if (message.type === 'clearQueue') {
          const state = await loadState();
          if (!state) {
            await respond(sendResponse, { ok: false, reason: 'storage read failed' });
            return;
          }
          const next = { ...state, items: [] };
          if (!(await saveState(next))) {
            await respond(sendResponse, { ok: false, reason: 'storage write failed' });
            return;
          }
          await renderBadge(next);
          await respond(sendResponse, { ok: true });
          return;
        }

        if (message.type === 'setEnabled') {
          const saved = await setEnabled(message.enabled);
          const state = await loadState();
          if (state) await renderBadge(state);
          await respond(
            sendResponse,
            saved ? { ok: true } : { ok: false, reason: 'storage write failed' },
          );
          return;
        }

        if (message.type === 'resume') {
          const state = await loadState();
          if (!state) {
            await respond(sendResponse, { ok: false, reason: 'storage read failed' });
            return;
          }
          const next = pause(state, false);
          const saved = await saveState(next);
          await respond(
            sendResponse,
            saved ? { ok: true } : { ok: false, reason: 'storage write failed' },
          );
          if (!saved) return;
          await renderBadge(next);
          if (next.items.length > 0) await scheduleDelay(Date.now());
          return;
        }

        if (message.type === 'drainNow') {
          const state = await loadState();
          if (!state) {
            await respond(sendResponse, { ok: false, reason: 'storage read failed' });
            return;
          }
          if (!state.paused && state.items.length > 0) await scheduleDelay(Date.now());
          await respond(sendResponse, { ok: true });
          return;
        }

        await respond(sendResponse, { ok: false, reason: 'unknown' });
      } catch (error) {
        await respond(sendResponse, {
          ok: false,
          reason: error instanceof Error ? error.message : 'handler error',
        });
      }
    });
    return true;
  });
});