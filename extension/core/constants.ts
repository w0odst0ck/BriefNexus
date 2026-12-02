export const STORAGE_KEY = 'queue';
export const ENABLED_KEY = 'enabled';
export const ALARM_TICK = 'tick';
export const ALARM_DELAY = 'delay';
export const TICK_MINUTES = 1;
export const JITTER_MIN_MS = 4000;
export const JITTER_MAX_MS = 16000;
export const MAX_FAILURE_STREAK = 3;
export const MAX_ATTEMPTS = 3;
export const FAILED_TTL_MS = 7 * 24 * 60 * 60 * 1000;
export const SWEEP_RETRY_MS = 30_000;
export const DEFAULT_DOWNLOAD_DIR = 'x-media';
export const SETTINGS_KEY = 'settings';

export type Msg =
  | { type: 'enqueue'; refs: { id: string; rawUrl: string }[] }
  | { type: 'remove'; ids: string[] }
  | { type: 'state' }
  | { type: 'setEnabled'; enabled: boolean }
  | { type: 'setDir'; dir: string }
  | { type: 'clearQueue' }
  | { type: 'resume' }
  | { type: 'drainNow' };