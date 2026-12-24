import { DOCUMENT, PLATFORM_ID } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { THEME_KEY, ThemeService } from './theme';

describe('ThemeService', () => {
  afterEach(() => {
    document.documentElement.removeAttribute('data-theme');
    localStorage.removeItem(THEME_KEY);
  });

  it('reads the theme the inline script applied', () => {
    document.documentElement.setAttribute('data-theme', 'dark');
    const theme = TestBed.inject(ThemeService);
    theme.init();
    expect(theme.theme()).toBe('dark');
  });

  it('toggles, applies the theme to the page, and remembers it', () => {
    document.documentElement.setAttribute('data-theme', 'light');
    const theme = TestBed.inject(ThemeService);
    theme.init();
    theme.toggle();
    expect(theme.theme()).toBe('dark');
    expect(document.documentElement.getAttribute('data-theme')).toBe('dark');
    expect(localStorage.getItem(THEME_KEY)).toBe('dark');
  });

  it('does nothing on the server, where the theme is unknown', () => {
    TestBed.configureTestingModule({ providers: [{ provide: PLATFORM_ID, useValue: 'server' }] });
    const theme = TestBed.inject(ThemeService);
    theme.init();
    theme.toggle();
    expect(theme.theme()).toBeNull();
    expect(TestBed.inject(DOCUMENT).documentElement.hasAttribute('data-theme')).toBe(false);
  });
});
