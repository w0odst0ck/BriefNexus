export function jitterDelay(minMs: number, maxMs: number, rand: () => number = Math.random): number {
  const lo = Math.max(0, Number.isFinite(minMs) ? minMs : 0);
  const hi = Math.max(0, Number.isFinite(maxMs) ? maxMs : 0);
  const low = Math.min(lo, hi);
  const high = Math.max(lo, hi);
  if (low === high) return low;
  return Math.floor(low + rand() * (high - low));
}