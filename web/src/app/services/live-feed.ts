import { Injectable, InjectionToken, PLATFORM_ID, computed, inject, signal } from '@angular/core';
import { DOCUMENT, isPlatformBrowser } from '@angular/common';
import { ApiConfig } from './api-config';
import { FeedEvent, SocketMessage } from './models';

/** The feed keeps the newest 50; the server's snapshot is 20 (ADR-016 D7, change 1). */
export const FEED_SIZE = 50;
/** Backoff on a drop or a failed connect: 1, 2, 4, 8, 16, then 30 s (ADR-015 D2). */
export const BACKOFF_S = [1, 2, 4, 8, 16, 30];
/** After 2 minutes of failing, stop and show a Try again button (step 8b plan, 2.4). */
export const GIVE_UP_AFTER_MS = 120_000;
/** The client heartbeat that keeps Render awake while a tab is open (ADR-015 D2). */
export const HEARTBEAT_MS = 60_000;
/** A tab hidden this long is disconnected, so a forgotten tab can't keep Render awake or
 * spend the day's caps on nobody (8b-2 review, section 3). */
export const HIDDEN_PAUSE_MS = 60_000;
/** The server closes a slow viewer, or the 21st, with 1013 (ADR-016 D7). */
export const CLOSE_TRY_AGAIN = 1013;

/**
 * - `connecting`: the first attempt;
 * - `live`: the snapshot arrived;
 * - `waking`: a drop or failed connect, retrying with backoff;
 * - `limit`: the daily cap was reached, never reconnects (ADR-015 D3);
 * - `full`: closed with 1013, reconnects only on retry();
 * - `gave-up`: 2 minutes of failures, reconnects only on retry();
 * - `paused`: the tab was hidden for 60 s; reconnects when it is visible again;
 * - `no-api`: no API address in production (8c-1), never connects.
 *
 * A browser can't see the HTTP status of a refused handshake, so a 403 for a wrong origin
 * looks like any failed connect: it backs off and then gives up.
 */
export type FeedStatus =
  'idle' | 'connecting' | 'live' | 'waking' | 'limit' | 'full' | 'gave-up' | 'paused' | 'no-api';

export interface SocketLike {
  onopen: ((ev: unknown) => void) | null;
  onmessage: ((ev: { data: unknown }) => void) | null;
  onclose: ((ev: { code: number }) => void) | null;
  onerror: ((ev: unknown) => void) | null;
  send(data: string): void;
  close(code?: number): void;
}

export const SOCKET_FACTORY = new InjectionToken<(url: string) => SocketLike>('SOCKET_FACTORY', {
  providedIn: 'root',
  factory: () => (url: string) => new WebSocket(url) as unknown as SocketLike,
});

/** Whether the page is hidden, and a way to hear when that changes (Page Visibility API). */
export interface Visibility {
  hidden(): boolean;
  onChange(listener: () => void): () => void;
}

export const PAGE_VISIBILITY = new InjectionToken<Visibility>('PAGE_VISIBILITY', {
  providedIn: 'root',
  factory: () => {
    const doc = inject(DOCUMENT);
    return {
      hidden: () => doc.visibilityState === 'hidden',
      onChange: (listener: () => void) => {
        doc.addEventListener('visibilitychange', listener);
        return () => doc.removeEventListener('visibilitychange', listener);
      },
    };
  },
});

/** Timers, injectable so tests can drive time. */
export const FEED_CLOCK = new InjectionToken<{
  now(): number;
  setTimeout(fn: () => void, ms: number): unknown;
  clearTimeout(handle: unknown): void;
  setInterval(fn: () => void, ms: number): unknown;
  clearInterval(handle: unknown): void;
}>('FEED_CLOCK', {
  providedIn: 'root',
  factory: () => ({
    now: () => Date.now(),
    setTimeout: (fn, ms) => setTimeout(fn, ms),
    clearTimeout: (h) => clearTimeout(h as ReturnType<typeof setTimeout>),
    setInterval: (fn, ms) => setInterval(fn, ms),
    clearInterval: (h) => clearInterval(h as ReturnType<typeof setInterval>),
  }),
});

@Injectable({ providedIn: 'root' })
export class LiveFeed {
  private readonly browser = isPlatformBrowser(inject(PLATFORM_ID));
  private readonly url = inject(ApiConfig).wsUrl;
  private readonly open = inject(SOCKET_FACTORY);
  private readonly clock = inject(FEED_CLOCK);
  private readonly visibility = inject(PAGE_VISIBILITY);

  private readonly _status = signal<FeedStatus>('idle');
  private readonly _events = signal<FeedEvent[]>([]);
  private readonly _pass = signal(1);

  /** Newest first, at most FEED_SIZE. */
  readonly events = this._events.asReadonly();
  readonly status = this._status.asReadonly();
  /** The demo's replay number (ADR-016 D11). */
  readonly pass = this._pass.asReadonly();
  /** Simulated time: the newest event's occurred_at, not the wall clock. */
  readonly simulatedTime = computed(() => this._events()[0]?.event.occurred_at ?? null);

  private socket: SocketLike | null = null;
  /** Whether the current socket has opened (a still-connecting one is closed on open). */
  private socketOpen = false;
  private attempt = 0;
  private failingSince: number | null = null;
  private retryTimer: unknown = null;
  private heartbeat: unknown = null;
  private stopped = false;
  private hiddenTimer: unknown = null;
  private stopWatching: (() => void) | null = null;

  /** Opens the socket. Does nothing outside the browser (ADR-004, plan section 2.4). */
  connect(): void {
    if (!this.browser || this.socket || this._status() === 'limit') {
      return;
    }
    if (this.url === null) {
      this._status.set('no-api');
      return;
    }
    this.stopped = false;
    this.watchVisibility();
    if (this._status() === 'idle' || this._status() === 'paused') {
      this._status.set('connecting');
    }
    const socket = this.open(this.url);
    this.socket = socket;
    this.socketOpen = false;
    let opened = false;
    socket.onopen = () => {
      opened = true;
      this.socketOpen = true;
      this.heartbeat = this.clock.setInterval(() => socket.send('{"type":"hb"}'), HEARTBEAT_MS);
    };
    socket.onmessage = (ev) => this.onMessage(ev.data);
    socket.onerror = () => undefined; // onclose follows and decides
    socket.onclose = (ev) => this.onClose(ev.code, opened);
  }

  /** The Try again button: after `full` or `gave-up`, never after `limit`. */
  retry(): void {
    if (this._status() !== 'full' && this._status() !== 'gave-up') {
      return;
    }
    this.attempt = 0;
    this.failingSince = null;
    this._status.set('connecting');
    this.connect();
  }

  /** Stops for good, as when the page is destroyed. */
  disconnect(): void {
    this.stopped = true;
    this.clearTimers();
    this.clearHiddenTimer();
    this.stopWatching?.();
    this.stopWatching = null;
    this.closeSocket();
  }

  /** Closes the socket. One still connecting is left to open and closed then, with nothing
   * handled in between: closing it earlier makes Chromium warn "WebSocket is closed before the
   * connection is established", as when a visitor leaves the dashboard at once (8c-4 gate). */
  private closeSocket(code?: number): void {
    const socket = this.socket;
    this.socket = null;
    if (socket === null) {
      return;
    }
    if (this.socketOpen) {
      socket.close(code);
      return;
    }
    socket.onmessage = null;
    socket.onerror = null;
    socket.onclose = null;
    socket.onopen = () => socket.close(code);
  }

  private watchVisibility(): void {
    if (this.stopWatching) {
      return;
    }
    this.stopWatching = this.visibility.onChange(() => this.onVisibilityChange());
    if (this.visibility.hidden()) {
      this.onVisibilityChange();
    }
  }

  private onVisibilityChange(): void {
    if (this.visibility.hidden()) {
      if (this.hiddenTimer === null && this._status() !== 'limit') {
        this.hiddenTimer = this.clock.setTimeout(() => this.pauseHidden(), HIDDEN_PAUSE_MS);
      }
      return;
    }
    this.clearHiddenTimer();
    if (this._status() === 'paused') {
      this.attempt = 0;
      this.failingSince = null;
      this.connect();
    }
  }

  /** Hidden for 60 s: close normally and wait for the tab to be visible again. */
  private pauseHidden(): void {
    this.hiddenTimer = null;
    if (this._status() === 'limit') {
      return;
    }
    this.stopped = true;
    this.clearTimers();
    this._status.set('paused');
    this.closeSocket(1000);
  }

  private clearHiddenTimer(): void {
    if (this.hiddenTimer !== null) {
      this.clock.clearTimeout(this.hiddenTimer);
      this.hiddenTimer = null;
    }
  }

  private onMessage(data: unknown): void {
    let message: SocketMessage;
    try {
      message = JSON.parse(String(data)) as SocketMessage;
    } catch {
      return;
    }
    if (message.type === 'limit') {
      this.stopped = true;
      this._status.set('limit');
      return;
    }
    if (message.type === 'snapshot') {
      if (message.pass !== this._pass()) {
        this._pass.set(message.pass);
      }
      // The server sends the snapshot oldest first; the feed is newest first.
      this._events.set([...message.events].reverse().slice(0, FEED_SIZE));
      this._status.set('live');
      this.attempt = 0;
      this.failingSince = null;
      return;
    }
    if (message.type === 'event') {
      if (message.pass < this._pass()) {
        return; // a late event from an older pass (ADR-016 D11)
      }
      if (message.pass > this._pass()) {
        this._pass.set(message.pass);
        this._events.set([]);
      }
      const next: FeedEvent = { id: message.id, event: message.event };
      // An event the feed already holds, such as the snapshot's newest arriving again as the
      // first live one, is dropped, so a transaction never shows twice (8b visual review, 1).
      this._events.update((events) =>
        events.some((e) => e.event.txn_id === next.event.txn_id)
          ? events
          : [next, ...events].slice(0, FEED_SIZE),
      );
    }
  }

  private onClose(code: number, opened: boolean): void {
    this.clearTimers();
    this.socket = null;
    if (this.stopped || this._status() === 'limit') {
      return;
    }
    if (opened && code === CLOSE_TRY_AGAIN) {
      this._status.set('full');
      return;
    }
    const now = this.clock.now();
    this.failingSince ??= now;
    if (now - this.failingSince >= GIVE_UP_AFTER_MS) {
      this._status.set('gave-up');
      return;
    }
    this._status.set('waking');
    const delay = BACKOFF_S[Math.min(this.attempt, BACKOFF_S.length - 1)] * 1000;
    this.attempt += 1;
    this.retryTimer = this.clock.setTimeout(() => {
      this.retryTimer = null;
      this.connect();
    }, delay);
  }

  private clearTimers(): void {
    if (this.retryTimer !== null) {
      this.clock.clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
    if (this.heartbeat !== null) {
      this.clock.clearInterval(this.heartbeat);
      this.heartbeat = null;
    }
  }
}
