import { PLATFORM_ID } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import {
  BACKOFF_S,
  CLOSE_TRY_AGAIN,
  FEED_CLOCK,
  FEED_SIZE,
  GIVE_UP_AFTER_MS,
  HEARTBEAT_MS,
  HIDDEN_PAUSE_MS,
  LiveFeed,
  PAGE_VISIBILITY,
  SOCKET_FACTORY,
  SocketLike,
} from './live-feed';
import { ApiConfig } from './api-config';
import { FeedEvent, SlimEvent } from './models';

class FakeSocket implements SocketLike {
  onopen: ((ev: unknown) => void) | null = null;
  onmessage: ((ev: { data: unknown }) => void) | null = null;
  onclose: ((ev: { code: number }) => void) | null = null;
  onerror: ((ev: unknown) => void) | null = null;
  sent: string[] = [];
  closed = false;
  constructor(readonly url: string) {}
  send(data: string): void {
    this.sent.push(data);
  }
  close(): void {
    this.closed = true;
  }
  // test helpers
  openNow(): void {
    this.onopen?.({});
  }
  receive(message: unknown): void {
    this.onmessage?.({ data: JSON.stringify(message) });
  }
  drop(code: number): void {
    this.onclose?.({ code });
  }
}

class FakeClock {
  t = 0;
  private next = 1;
  timers = new Map<number, { at: number; fn: () => void; every?: number }>();
  now = () => this.t;
  setTimeout = (fn: () => void, ms: number) => this.add(fn, ms);
  setInterval = (fn: () => void, ms: number) => this.add(fn, ms, ms);
  clearTimeout = (h: unknown) => this.timers.delete(h as number);
  clearInterval = (h: unknown) => this.timers.delete(h as number);
  private add(fn: () => void, ms: number, every?: number): number {
    const id = this.next++;
    this.timers.set(id, { at: this.t + ms, fn, every });
    return id;
  }
  advance(ms: number): void {
    const end = this.t + ms;
    for (;;) {
      const due = [...this.timers.entries()]
        .filter(([, timer]) => timer.at <= end)
        .sort((a, b) => a[1].at - b[1].at)[0];
      if (!due) break;
      const [id, timer] = due;
      this.t = timer.at;
      if (timer.every) timer.at += timer.every;
      else this.timers.delete(id);
      timer.fn();
    }
    this.t = end;
  }
  pendingDelays(): number[] {
    return [...this.timers.values()].filter((t) => !t.every).map((t) => t.at - this.t);
  }
}

class FakeVisibility {
  isHidden = false;
  private listeners: (() => void)[] = [];
  hidden = () => this.isHidden;
  onChange = (listener: () => void) => {
    this.listeners.push(listener);
    return () => (this.listeners = this.listeners.filter((l) => l !== listener));
  };
  set(hidden: boolean): void {
    this.isHidden = hidden;
    this.listeners.forEach((l) => l());
  }
}

function event(n: number): SlimEvent {
  return {
    txn_id: `00000000-0000-0000-0000-${String(n).padStart(12, '0')}`,
    occurred_at: new Date(Date.UTC(2026, 0, 15, 12, 0, n)).toISOString(),
    scored_at: new Date(Date.UTC(2026, 0, 15, 12, 0, n)).toISOString(),
    account_id: 'acc_000001',
    amount_minor: 1000 + n,
    currency: 'NGN',
    merchant_id: 'm1',
    merchant_category: 'grocery',
    channel: 'card_present',
    geo: { country: 'NG', city: 'Lagos', lat: 6.5, lon: 3.4 },
    rule_hits: [],
    anomaly_score: 0.4,
    flagged: false,
    flag_reasons: [],
    score_latency_ms: 3,
  };
}

function feedEvent(n: number): FeedEvent {
  return { id: `${n}-0`, event: event(n) };
}

function setup(platform = 'browser', wsUrl: string | null = 'ws://localhost:8000/ws/events') {
  const sockets: FakeSocket[] = [];
  const clock = new FakeClock();
  const visibility = new FakeVisibility();
  TestBed.configureTestingModule({
    providers: [
      { provide: PLATFORM_ID, useValue: platform },
      { provide: ApiConfig, useValue: { httpUrl: null, wsUrl } },
      {
        provide: SOCKET_FACTORY,
        useValue: (url: string) => sockets[sockets.push(new FakeSocket(url)) - 1],
      },
      { provide: FEED_CLOCK, useValue: clock },
      { provide: PAGE_VISIBILITY, useValue: visibility },
    ],
  });
  const feed = TestBed.inject(LiveFeed);
  return { feed, sockets, clock, visibility, last: () => sockets[sockets.length - 1] };
}

describe('LiveFeed', () => {
  it('never opens a socket during a server render', () => {
    const { feed, sockets } = setup('server');
    feed.connect();
    expect(sockets.length).toBe(0);
    expect(feed.status()).toBe('idle');
  });

  it('opens no socket and never retries when there is no API (8c-1)', () => {
    const { feed, sockets, clock, visibility } = setup('browser', null);
    feed.connect();
    expect(sockets.length).toBe(0);
    expect(feed.status()).toBe('no-api');
    clock.advance(GIVE_UP_AFTER_MS * 2);
    visibility.set(true);
    visibility.set(false);
    feed.retry();
    feed.connect();
    expect(sockets.length).toBe(0);
    expect(feed.status()).toBe('no-api');
  });

  it('shows the snapshot newest first, then puts live events on top', () => {
    const { feed, last } = setup();
    feed.connect();
    expect(last().url).toBe('ws://localhost:8000/ws/events');
    last().openNow();
    last().receive({ type: 'snapshot', pass: 1, events: [feedEvent(1), feedEvent(2)] });
    expect(feed.status()).toBe('live');
    last().receive({ type: 'event', pass: 1, ...feedEvent(3) });
    expect(feed.events().map((e) => e.id)).toEqual(['3-0', '2-0', '1-0']);
    expect(feed.simulatedTime()).toBe(event(3).occurred_at);
  });

  it('shows an event once when the snapshot and the live stream both carry it', () => {
    const { feed, last } = setup();
    feed.connect();
    last().openNow();
    last().receive({ type: 'snapshot', pass: 1, events: [feedEvent(1), feedEvent(2)] });
    last().receive({ type: 'event', pass: 1, ...feedEvent(2) });
    last().receive({ type: 'event', pass: 1, ...feedEvent(3) });
    expect(feed.events().map((e) => e.id)).toEqual(['3-0', '2-0', '1-0']);
  });

  it(`keeps at most ${FEED_SIZE} events`, () => {
    const { feed, last } = setup();
    feed.connect();
    last().openNow();
    last().receive({ type: 'snapshot', pass: 1, events: [] });
    for (let n = 0; n < FEED_SIZE + 5; n++) {
      last().receive({ type: 'event', pass: 1, ...feedEvent(n) });
    }
    expect(feed.events().length).toBe(FEED_SIZE);
    expect(feed.events()[0].id).toBe(`${FEED_SIZE + 4}-0`);
  });

  it('clears on a new pass and drops late events from the older pass', () => {
    const { feed, last } = setup();
    feed.connect();
    last().openNow();
    last().receive({ type: 'snapshot', pass: 1, events: [feedEvent(1)] });
    last().receive({ type: 'event', pass: 2, ...feedEvent(100) });
    last().receive({ type: 'event', pass: 1, ...feedEvent(2) });
    expect(feed.pass()).toBe(2);
    expect(feed.events().map((e) => e.id)).toEqual(['100-0']);
  });

  it('never reconnects after limit', () => {
    const { feed, sockets, clock, last } = setup();
    feed.connect();
    last().openNow();
    last().receive({ type: 'snapshot', pass: 1, events: [] });
    last().receive({ type: 'limit' });
    last().drop(1000);
    clock.advance(10 * 60_000);
    feed.retry();
    feed.connect();
    expect(feed.status()).toBe('limit');
    expect(sockets.length).toBe(1);
  });

  it('shows full on 1013 and reconnects only when asked', () => {
    const { feed, sockets, clock, last } = setup();
    feed.connect();
    last().openNow();
    last().drop(CLOSE_TRY_AGAIN);
    clock.advance(10 * 60_000);
    expect(feed.status()).toBe('full');
    expect(sockets.length).toBe(1);
    feed.retry();
    expect(sockets.length).toBe(2);
    expect(feed.status()).toBe('connecting');
  });

  it('backs off 1, 2, 4, 8, 16, then 30 s, and gives up after 2 minutes', () => {
    const { feed, sockets, clock, last } = setup();
    feed.connect();
    const delays: number[] = [];
    while (feed.status() !== 'gave-up') {
      last().drop(1006); // a failed connect: Render asleep, or a refused handshake
      if (feed.status() === 'gave-up') break;
      expect(feed.status()).toBe('waking');
      delays.push(clock.pendingDelays()[0] / 1000);
      clock.advance(clock.pendingDelays()[0]);
    }
    expect(delays.slice(0, BACKOFF_S.length)).toEqual(BACKOFF_S);
    expect(delays.slice(BACKOFF_S.length).every((d) => d === 30)).toBe(true);
    expect(clock.t).toBeGreaterThanOrEqual(GIVE_UP_AFTER_MS);
    expect(clock.t).toBeLessThan(GIVE_UP_AFTER_MS + 30_000);
    const opened = sockets.length;
    clock.advance(10 * 60_000);
    expect(sockets.length).toBe(opened);
    feed.retry();
    expect(sockets.length).toBe(opened + 1);
  });

  it('a snapshot after a drop resets the backoff', () => {
    const { feed, clock, last } = setup();
    feed.connect();
    last().drop(1006);
    clock.advance(1000);
    last().openNow();
    last().receive({ type: 'snapshot', pass: 1, events: [] });
    last().drop(1006);
    expect(clock.pendingDelays()).toEqual([1000]);
  });

  it(`sends a heartbeat every ${HEARTBEAT_MS / 1000} s while open, and stops when closed`, () => {
    const { feed, clock, last } = setup();
    feed.connect();
    const socket = last();
    socket.openNow();
    clock.advance(HEARTBEAT_MS * 2);
    expect(socket.sent).toEqual(['{"type":"hb"}', '{"type":"hb"}']);
    feed.disconnect();
    clock.advance(HEARTBEAT_MS * 2);
    expect(socket.sent.length).toBe(2);
    expect(socket.closed).toBe(true);
  });

  for (const code of [1001, 1006, 1012]) {
    it(`leaves Live when the server closes an open socket with ${code}, and reconnects`, () => {
      const { feed, sockets, clock, last } = setup();
      feed.connect();
      last().openNow();
      last().receive({ type: 'snapshot', pass: 1, events: [feedEvent(1)] });
      expect(feed.status()).toBe('live');
      last().drop(code); // a server shutdown or restart, as when Render spins the instance down
      expect(feed.status()).toBe('waking');
      clock.advance(1000);
      expect(sockets.length).toBe(2);
    });
  }

  it('closes a still-connecting socket only once it opens, and handles nothing before', () => {
    const { feed, clock, last } = setup();
    feed.connect();
    const socket = last();
    feed.disconnect();
    expect(socket.closed).toBe(false);
    socket.receive({ type: 'snapshot', pass: 1, events: [feedEvent(1)] });
    expect(feed.events()).toEqual([]);
    socket.openNow();
    expect(socket.closed).toBe(true);
    clock.advance(HEARTBEAT_MS * 2);
    expect(socket.sent).toEqual([]);
  });

  describe('a hidden tab (8b-2 review, section 3)', () => {
    function live() {
      const t = setup();
      t.feed.connect();
      t.last().openNow();
      t.last().receive({ type: 'snapshot', pass: 1, events: [feedEvent(1)] });
      return t;
    }

    it(`stays connected when hidden for ${HIDDEN_PAUSE_MS / 1000 - 1} s`, () => {
      const { feed, clock, visibility, last } = live();
      visibility.set(true);
      clock.advance(HIDDEN_PAUSE_MS - 1000);
      expect(last().closed).toBe(false);
      expect(feed.status()).toBe('live');
    });

    it(`closes normally and shows paused after ${HIDDEN_PAUSE_MS / 1000} s hidden`, () => {
      const { feed, clock, visibility, last } = live();
      const socket = last();
      visibility.set(true);
      clock.advance(HIDDEN_PAUSE_MS);
      expect(socket.closed).toBe(true);
      expect(feed.status()).toBe('paused');
      socket.drop(1000); // the close event arrives: no reconnect while hidden
      clock.advance(10 * 60_000);
      expect(feed.status()).toBe('paused');
    });

    it('reconnects when the tab is visible again', () => {
      const { feed, sockets, clock, visibility } = live();
      visibility.set(true);
      clock.advance(HIDDEN_PAUSE_MS);
      visibility.set(false);
      expect(sockets.length).toBe(2);
      expect(feed.status()).toBe('connecting');
    });

    it('a short hide resets the clock', () => {
      const { feed, clock, visibility } = live();
      visibility.set(true);
      clock.advance(HIDDEN_PAUSE_MS - 1000);
      visibility.set(false);
      visibility.set(true);
      clock.advance(HIDDEN_PAUSE_MS - 1000);
      expect(feed.status()).toBe('live');
    });

    it('does not reconnect after limit, even when visible again', () => {
      const { feed, sockets, clock, visibility, last } = live();
      last().receive({ type: 'limit' });
      last().drop(1000);
      visibility.set(true);
      clock.advance(HIDDEN_PAUSE_MS);
      visibility.set(false);
      expect(feed.status()).toBe('limit');
      expect(sockets.length).toBe(1);
    });
  });
});
