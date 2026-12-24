/**
 * How a REST call ended, in the terms the page shows (step 8b plan, section 2.3):
 * - `ok`: the value;
 * - `paused`: a 429, the daily REST budget is used up until 00:00 UTC;
 * - `waking`: a timeout, a network error or a 5xx, most often Render waking from sleep;
 * - `failed`: any other status, which the page shows as unavailable.
 */
export type Result<T> =
  | { kind: 'ok'; value: T }
  | { kind: 'paused' }
  | { kind: 'waking' }
  | { kind: 'failed'; status: number };

export function classifyStatus(status: number): Result<never> {
  if (status === 429) {
    return { kind: 'paused' };
  }
  if (status === 0 || status >= 500) {
    return { kind: 'waking' };
  }
  return { kind: 'failed', status };
}
