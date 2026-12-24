import { PLATFORM_ID, TransferState, makeStateKey } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { ApiConfig, DEFAULT_API_URL } from './api-config';

describe('ApiConfig', () => {
  const env = (globalThis as unknown as { process: { env: Record<string, string | undefined> } })
    .process.env;
  afterEach(() => {
    delete env['FRAUDSVC_API_URL'];
    delete env['VERCEL_ENV'];
  });

  it('reads FRAUDSVC_API_URL on the server and puts it in TransferState', () => {
    env['FRAUDSVC_API_URL'] = 'https://fraudsvc.example/';
    TestBed.configureTestingModule({ providers: [{ provide: PLATFORM_ID, useValue: 'server' }] });
    const config = TestBed.inject(ApiConfig);
    expect(config.httpUrl).toBe('https://fraudsvc.example');
    expect(config.wsUrl).toBe('wss://fraudsvc.example/ws/events');
    expect(JSON.parse(TestBed.inject(TransferState).toJson())).toEqual({
      'fraudsvc.apiUrl': 'https://fraudsvc.example',
    });
  });

  it('in the browser, ignores the environment and uses what the server handed over', () => {
    env['FRAUDSVC_API_URL'] = 'https://ignored.example';
    TestBed.configureTestingModule({ providers: [{ provide: PLATFORM_ID, useValue: 'browser' }] });
    expect(TestBed.inject(ApiConfig).httpUrl).toBe(DEFAULT_API_URL);
  });

  it('hands the browser "no API" in production with the variable unset (8c-1)', () => {
    env['VERCEL_ENV'] = 'production';
    TestBed.configureTestingModule({ providers: [{ provide: PLATFORM_ID, useValue: 'server' }] });
    const config = TestBed.inject(ApiConfig);
    expect(config.httpUrl).toBeNull();
    expect(config.wsUrl).toBeNull();
    expect(JSON.parse(TestBed.inject(TransferState).toJson())).toEqual({ 'fraudsvc.apiUrl': '' });
  });

  it('in the browser, reads "no API" from what the server handed over', () => {
    TestBed.configureTestingModule({ providers: [{ provide: PLATFORM_ID, useValue: 'browser' }] });
    TestBed.inject(TransferState).set(makeStateKey<string>('fraudsvc.apiUrl'), '');
    const config = TestBed.inject(ApiConfig);
    expect(config.httpUrl).toBeNull();
    expect(config.wsUrl).toBeNull();
  });
});
