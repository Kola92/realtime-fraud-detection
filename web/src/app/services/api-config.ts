import { Injectable, PLATFORM_ID, TransferState, inject, makeStateKey } from '@angular/core';
import { isPlatformServer } from '@angular/common';
import { DEFAULT_API_URL, resolveApiUrl } from './api-url';

export { DEFAULT_API_URL } from './api-url';

/** An empty string in TransferState means "no API" (JSON keeps it as it is). */
const API_URL_KEY = makeStateKey<string>('fraudsvc.apiUrl');

/**
 * The API's address, read from FRAUDSVC_API_URL by the server render and handed to the
 * browser through TransferState, so a new address needs no rebuild (step 8b plan, section 4).
 * `null` means there is no API to call: production with the variable unset (8c-1).
 */
@Injectable({ providedIn: 'root' })
export class ApiConfig {
  readonly httpUrl: string | null;
  readonly wsUrl: string | null;

  constructor() {
    const state = inject(TransferState);
    if (isPlatformServer(inject(PLATFORM_ID))) {
      const env = (globalThis as { process?: { env: Record<string, string | undefined> } }).process
        ?.env;
      state.set(API_URL_KEY, resolveApiUrl(env) ?? '');
    }
    this.httpUrl = state.get(API_URL_KEY, DEFAULT_API_URL) || null;
    this.wsUrl = this.httpUrl ? this.httpUrl.replace(/^http/, 'ws') + '/ws/events' : null;
  }
}
