import { Injectable, PLATFORM_ID, inject, signal } from '@angular/core';
import { DOCUMENT, isPlatformBrowser } from '@angular/common';

export type Theme = 'light' | 'dark';
export const THEME_KEY = 'fraudsvc-theme';

/**
 * Light or dark (step 8b-5). The server doesn't know the visitor's choice, so it renders no
 * theme and the CSS follows the system setting; the inline script in index.html applies a saved
 * choice before the first paint. This service reads that state in the browser and changes it.
 */
@Injectable({ providedIn: 'root' })
export class ThemeService {
  private readonly doc = inject(DOCUMENT);
  private readonly browser = isPlatformBrowser(inject(PLATFORM_ID));
  private readonly _theme = signal<Theme | null>(null);

  /** The theme in effect, or null on the server, where it isn't known. */
  readonly theme = this._theme.asReadonly();

  /** Reads the theme in effect. Call once, in the browser, after hydration. */
  init(): void {
    if (!this.browser) {
      return;
    }
    const chosen = this.doc.documentElement.getAttribute('data-theme');
    if (chosen === 'dark' || chosen === 'light') {
      this._theme.set(chosen);
      return;
    }
    const prefersDark = this.doc.defaultView?.matchMedia?.('(prefers-color-scheme: dark)').matches;
    this._theme.set(prefersDark ? 'dark' : 'light');
  }

  toggle(): void {
    this.set(this._theme() === 'dark' ? 'light' : 'dark');
  }

  set(theme: Theme): void {
    if (!this.browser) {
      return;
    }
    this._theme.set(theme);
    this.doc.documentElement.setAttribute('data-theme', theme);
    try {
      this.doc.defaultView?.localStorage.setItem(THEME_KEY, theme);
    } catch {
      // Storage can be blocked (private mode, settings); the choice then lasts for this page.
    }
  }
}
