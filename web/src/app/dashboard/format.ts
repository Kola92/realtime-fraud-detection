/** Display helpers. Event times are simulated, so they print as UTC, never local. */

export function money(amountMinor: number, currency: string): string {
  return new Intl.NumberFormat('en-GB', { style: 'currency', currency }).format(amountMinor / 100);
}

export function utcTime(iso: string): string {
  return iso.slice(11, 19);
}

export function utcDateTime(iso: string): string {
  return `${iso.slice(0, 10)} ${iso.slice(11, 16)} UTC`;
}

export function percent(fraction: number, digits = 1): string {
  return `${(fraction * 100).toFixed(digits)}%`;
}

/** The value at quantile q of the sorted values, by nearest rank. Null when empty. */
export function quantile(values: number[], q: number): number | null {
  if (values.length === 0) {
    return null;
  }
  const sorted = [...values].sort((a, b) => a - b);
  const rank = Math.max(1, Math.ceil(q * sorted.length));
  return sorted[rank - 1];
}

/** The browser's local time at the next 00:00 UTC, as "01:00". */
export function localTimeOfNextUtcMidnight(now: Date): string {
  const next = Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate() + 1);
  return new Date(next).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}
