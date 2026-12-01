export function jitterDelay(minMs: number, maxMs: number, rand: () => number = Math.random): number {
  const lo = Math.max(0, Number.isFinite(minMs) ? minMs : 0);
  const hi = Math.max(0, Number.isFinite(maxMs) ? maxMs : 0);
  const low = Math.min(lo, hi);
  const high = Math.max(lo, hi);
  if (low === high) return low;
  return Math.floor(low + rand() * (high - low));
}

export const RETRY_DELAYS_MS = [30_000, 120_000, 600_000] as const;

export function retryDelay(attempts: number): number {
  if (!Number.isFinite(attempts) || attempts <= 0) return RETRY_DELAYS_MS[0];
  const index = Math.max(0, Math.min(Math.floor(attempts) - 1, RETRY_DELAYS_MS.length - 1));
  return RETRY_DELAYS_MS[index] ?? RETRY_DELAYS_MS[0];
}