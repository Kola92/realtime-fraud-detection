import { Injectable, PLATFORM_ID, TransferState, inject, makeStateKey } from '@angular/core';
import { isPlatformServer } from '@angular/common';

const API_URL_KEY = makeStateKey<string>('fraudsvc.apiUrl');
export const DEFAULT_API_URL = 'http://localhost:8000';

/**
 * The API's address, read from FRAUDSVC_API_URL by the server render and handed to the
 * browser through TransferState, so a new address needs no rebuild (step 8b plan, section 4).
 */
@Injectable({ providedIn: 'root' })
export class ApiConfig {
  readonly httpUrl: string;
  readonly wsUrl: string;

  constructor() {
    const state = inject(TransferState);
    if (isPlatformServer(inject(PLATFORM_ID))) {
      const env = (globalThis as { process?: { env: Record<string, string | undefined> } }).process
        ?.env;
      state.set(API_URL_KEY, trimSlash(env?.['FRAUDSVC_API_URL'] || DEFAULT_API_URL));
    }
    this.httpUrl = state.get(API_URL_KEY, DEFAULT_API_URL);
    this.wsUrl = this.httpUrl.replace(/^http/, 'ws') + '/ws/events';
  }
}

function trimSlash(url: string): string {
  return url.endsWith('/') ? url.slice(0, -1) : url;
}
