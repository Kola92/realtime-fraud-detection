import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import { Injectable, PLATFORM_ID, inject } from '@angular/core';
import { isPlatformServer } from '@angular/common';
import { Observable, TimeoutError, catchError, map, of, timeout } from 'rxjs';
import { ApiConfig } from './api-config';
import { Alerts, ModelInfo, Stats } from './models';
import { Result, classifyStatus } from './results';

/** The server render waits at most 1.5 s for Render, which is often asleep (decision A). */
export const SERVER_TIMEOUT_MS = 1500;
export const BROWSER_TIMEOUT_MS = 10_000;
/** The browser asks for 50 alerts; the server never asks for alerts at all (decision A). */
export const ALERTS_LIMIT = 50;

@Injectable({ providedIn: 'root' })
export class ApiClient {
  private readonly http = inject(HttpClient);
  private readonly base = inject(ApiConfig).httpUrl;
  private readonly onServer = isPlatformServer(inject(PLATFORM_ID));

  /** `fresh` skips the copy the server render handed over, so the answer is the API's own
   * newest counts even while hydration's transfer cache is still serving (ADR-017 D26). */
  stats(fresh = false): Observable<Result<Stats>> {
    return this.get<Stats>('/api/v1/stats', fresh);
  }

  model(): Observable<Result<ModelInfo>> {
    return this.get<ModelInfo>('/api/v1/model');
  }

  /** Browser only: on the server this answers `failed` without a request. */
  alerts(): Observable<Result<Alerts>> {
    if (this.onServer) {
      return of({ kind: 'failed', status: 0 } as const);
    }
    return this.get<Alerts>(`/api/v1/alerts?limit=${ALERTS_LIMIT}`);
  }

  private get<T>(path: string, fresh = false): Observable<Result<T>> {
    if (this.base === null) {
      // No API in production (8c-1): answer without a request, so nothing tries localhost.
      return of({ kind: 'failed', status: 0 } as const);
    }
    const request = fresh
      ? this.http.get<T>(this.base + path, { transferCache: false })
      : this.http.get<T>(this.base + path);
    return request.pipe(
      timeout(this.onServer ? SERVER_TIMEOUT_MS : BROWSER_TIMEOUT_MS),
      map((value): Result<T> => ({ kind: 'ok', value })),
      catchError((error: unknown) => {
        if (error instanceof TimeoutError) {
          return of({ kind: 'waking' } as const);
        }
        if (error instanceof HttpErrorResponse) {
          return of(classifyStatus(error.status));
        }
        return of({ kind: 'waking' } as const);
      }),
    );
  }
}
