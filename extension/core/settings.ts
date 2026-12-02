import { DEFAULT_DOWNLOAD_DIR } from './constants.ts';

export interface Settings {
  downloadDir: string;
}

export const DEFAULT_SETTINGS: Settings = { downloadDir: `${DEFAULT_DOWNLOAD_DIR}/` };

const MAX_DIR_LENGTH = 100;
const INVALID_DIR_CHARS = /[:*?"<>|]/;
const WINDOWS_DRIVE = /^[A-Za-z]:/;

export function normalizeDir(input: string): string | null {
  if (typeof input !== 'string') return null;

  const trimmed = input.trim();
  if (trimmed === '') return null;
  if (trimmed.startsWith('/') || trimmed.startsWith('\\')) return null;
  if (WINDOWS_DRIVE.test(trimmed)) return null;
  if (trimmed.includes('..')) return null;
  if (INVALID_DIR_CHARS.test(trimmed)) return null;

  const slashed = trimmed.replace(/\\/g, '/');
  const stripped = slashed.replace(/^\/+|\/+$/g, '');
  if (stripped === '') return null;

  const normalized = `${stripped}/`;
  if (normalized.length > MAX_DIR_LENGTH) return null;

  return normalized;
}

export function sanitizeSettings(raw: unknown): Settings {
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) {
    return DEFAULT_SETTINGS;
  }

  const value = (raw as Record<string, unknown>).downloadDir;
  const dir = typeof value === 'string' ? normalizeDir(value) : null;
  if (dir === null) return DEFAULT_SETTINGS;

  return { downloadDir: dir };
}
