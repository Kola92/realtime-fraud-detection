import { DEFAULT_API_URL, resolveApiUrl } from './api-url';

describe('resolveApiUrl', () => {
  it('uses FRAUDSVC_API_URL when it is set, without a trailing slash', () => {
    expect(
      resolveApiUrl({ FRAUDSVC_API_URL: 'https://api.example/', VERCEL_ENV: 'production' }),
    ).toBe('https://api.example');
  });

  it('gives no API in production when the variable is unset or blank (8c-1)', () => {
    expect(resolveApiUrl({ VERCEL_ENV: 'production' })).toBeNull();
    expect(resolveApiUrl({ VERCEL_ENV: 'production', FRAUDSVC_API_URL: '  ' })).toBeNull();
  });

  it('keeps the localhost default on previews and in development', () => {
    expect(resolveApiUrl({ VERCEL_ENV: 'preview' })).toBe(DEFAULT_API_URL);
    expect(resolveApiUrl({})).toBe(DEFAULT_API_URL);
    expect(resolveApiUrl(undefined)).toBe(DEFAULT_API_URL);
  });
});
