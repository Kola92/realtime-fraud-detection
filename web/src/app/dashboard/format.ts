/** Display helpers. Event times are simulated, so they print as UTC, never local. */

const MONEY = new Map<string, Intl.NumberFormat>();

function moneyFormat(currency: string): Intl.NumberFormat {
  let format = MONEY.get(currency);
  if (!format) {
    format = new Intl.NumberFormat('en-GB', {
      style: 'currency',
      currency,
      currencyDisplay: 'narrowSymbol',
    });
    MONEY.set(currency, format);
  }
  return format;
}

/** An amount in its own currency: minor units divided by that currency's own factor (100 for
 * NGN, USD, GBP and EUR; 1 for a currency with no minor unit), never as naira (ADR-008). */
export function money(amountMinor: number, currency: string): string {
  const format = moneyFormat(currency);
  const digits = format.resolvedOptions().maximumFractionDigits ?? 2;
  return format.format(amountMinor / 10 ** digits);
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

/** Merchant category codes the generator uses (producer/population.py), in plain words. */
const MCC: Record<string, string> = {
  '4121': 'Ride-hailing',
  '4814': 'Airtime and data',
  '4829': 'Money transfer',
  '4900': 'Utilities',
  '5311': 'Department store',
  '5411': 'Groceries',
  '5541': 'Fuel',
  '5732': 'Electronics',
  '5812': 'Restaurants',
  '5912': 'Pharmacy',
  '5999': 'Retail',
};

export function category(mcc: string): string {
  return MCC[mcc] ?? `MCC ${mcc}`;
}

const CHANNELS: Record<string, string> = {
  card_present: 'Card in store',
  card_online: 'Card online',
  transfer: 'Transfer',
  ussd: 'USSD',
};

export function channel(value: string): string {
  return CHANNELS[value] ?? value;
}

/** Rule names (core/rules.py, docs/RULES_AND_SCENARIOS.md), in plain words. */
const RULES: Record<string, string> = {
  R001: 'Velocity burst',
  R002: 'Impossible travel',
  R003: 'Card testing',
  R004: 'Takeover pattern',
  R005: 'Account drain',
  R006: 'New device, high value',
  R007: 'Many countries in 24 h',
  R008: 'Odd-hour foreign card',
};

export function ruleName(code: string): string {
  return RULES[code] ?? code;
}
