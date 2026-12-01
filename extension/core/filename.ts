import { isSafeId } from './guard.ts';

export function itemIdFromFilename(filename: string): string | null {
  const base = filename.split(/[\\/]/).pop() ?? '';
  const dot = base.lastIndexOf('.');
  const stem = dot > 0 ? base.slice(0, dot) : base;
  const withoutSuffix = stem.replace(/ \(\d+\)$/, '');
  return isSafeId(withoutSuffix) ? withoutSuffix : null;
}

export function isOurDownload(filename: string): boolean {
  return itemIdFromFilename(filename) !== null;
}