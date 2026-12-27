import { PLATFORM_ID } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { HttpRequest, provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { firstValueFrom } from 'rxjs';
import { ALERTS_LIMIT, ApiClient, SERVER_TIMEOUT_MS } from './api-client';
import { ApiConfig } from './api-config';
import { Result } from './results';
import { transferredOnly } from './transfer';

function setup(platform = 'browser', httpUrl: string | null = 'http://localhost:8000') {
  TestBed.configureTestingModule({
    providers: [
      { provide: PLATFORM_ID, useValue: platform },
      { provide: ApiConfig, useValue: { httpUrl, wsUrl: null } },
      provideHttpClient(),
      provideHttpClientTesting(),
    ],
  });
  return { api: TestBed.inject(ApiClient), http: TestBed.inject(HttpTestingController) };
}

describe('ApiClient', () => {
  afterEach(() => TestBed.inject(HttpTestingController).verify());

  it('makes no request when there is no API, on the server or in the browser (8c-1)', async () => {
    for (const platform of ['server', 'browser']) {
      TestBed.resetTestingModule();
      const { api } = setup(platform, null);
      expect(await firstValueFrom(api.stats())).toEqual({ kind: 'failed', status: 0 });
      expect(await firstValueFrom(api.model())).toEqual({ kind: 'failed', status: 0 });
      expect(await firstValueFrom(api.alerts())).toEqual({ kind: 'failed', status: 0 });
      TestBed.inject(HttpTestingController).verify();
    }
  });

  it('answers ok with the value', async () => {
    const { api, http } = setup();
    const result = firstValueFrom(api.stats());
    http.expectOne('http://localhost:8000/api/v1/stats').flush({ window_events: 3 });
    expect(await result).toEqual({ kind: 'ok', value: { window_events: 3 } });
  });

  it('asks past the transfer cache only for fresh stats (ADR-017 D26)', async () => {
    const { api, http } = setup();
    const cached = firstValueFrom(api.stats());
    const plain = http.expectOne('http://localhost:8000/api/v1/stats');
    expect(plain.request.transferCache).toBeUndefined();
    plain.flush({ window_events: 1 });
    await cached;
    const fresh = firstValueFrom(api.stats(true));
    const req = http.expectOne('http://localhost:8000/api/v1/stats');
    expect(req.request.transferCache).toBe(false);
    req.flush({ window_events: 2 });
    expect(await fresh).toEqual({ kind: 'ok', value: { window_events: 2 } });
  });

  it.each([
    [429, 'paused'],
    [503, 'waking'],
    [500, 'waking'],
    [404, 'failed'],
  ])('maps HTTP %i to %s', async (status, kind) => {
    const { api, http } = setup();
    const result = firstValueFrom(api.model());
    http.expectOne('http://localhost:8000/api/v1/model').flush('x', { status, statusText: 'x' });
    expect(((await result) as Result<unknown>).kind).toBe(kind);
  });

  it('maps a network error to waking', async () => {
    const { api, http } = setup();
    const result = firstValueFrom(api.stats());
    http.expectOne('http://localhost:8000/api/v1/stats').error(new ProgressEvent('error'));
    expect((await result).kind).toBe('waking');
  });

  it(`gives up after ${SERVER_TIMEOUT_MS} ms on the server and calls it waking`, async () => {
    vi.useFakeTimers();
    try {
      const { api, http } = setup('server');
      const result = firstValueFrom(api.stats());
      const pending = http.expectOne('http://localhost:8000/api/v1/stats');
      vi.advanceTimersByTime(SERVER_TIMEOUT_MS + 1);
      expect((await result).kind).toBe('waking');
      expect(pending.cancelled).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it('never fetches alerts during a server render', async () => {
    const { api, http } = setup('server');
    expect((await firstValueFrom(api.alerts())).kind).toBe('failed');
    http.expectNone(() => true);
  });

  it(`asks the browser for ${ALERTS_LIMIT} alerts`, async () => {
    const { api, http } = setup();
    const result = firstValueFrom(api.alerts());
    http
      .expectOne(`http://localhost:8000/api/v1/alerts?limit=${ALERTS_LIMIT}`)
      .flush({ count: 0, events: [] });
    expect((await result).kind).toBe('ok');
  });
});

describe('transferredOnly', () => {
  it('hands the browser stats and model only', () => {
    const req = (url: string) => new HttpRequest('GET', url);
    expect(transferredOnly(req('https://api.example/api/v1/stats'))).toBe(true);
    expect(transferredOnly(req('https://api.example/api/v1/model'))).toBe(true);
    expect(transferredOnly(req('https://api.example/api/v1/alerts?limit=50'))).toBe(false);
  });
});
