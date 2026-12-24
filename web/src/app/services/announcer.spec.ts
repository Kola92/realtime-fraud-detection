import { signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { ANNOUNCE_EVERY_MS, FeedAnnouncer } from './announcer';
import { FEED_CLOCK, FEED_SIZE } from './live-feed';
import { FeedEvent } from './models';

function item(n: number, flagged = false): FeedEvent {
  return { id: `${n}-0`, event: { flagged } as FeedEvent['event'] };
}

function setup() {
  let tick: (() => void) | null = null;
  const clock = {
    now: () => 0,
    setTimeout: vi.fn(),
    clearTimeout: vi.fn(),
    setInterval: vi.fn((fn: () => void, ms: number) => {
      expect(ms).toBe(ANNOUNCE_EVERY_MS);
      tick = fn;
      return 1;
    }),
    clearInterval: vi.fn(),
  };
  TestBed.configureTestingModule({
    providers: [FeedAnnouncer, { provide: FEED_CLOCK, useValue: clock }],
  });
  const announcer = TestBed.inject(FeedAnnouncer);
  const events = signal<FeedEvent[]>([item(1)]);
  announcer.start(events);
  return { announcer, events, clock, fire: () => tick!() };
}

describe('FeedAnnouncer', () => {
  it('says nothing per event, and one summary per 10 s', () => {
    const t = setup();
    for (let n = 2; n <= 16; n += 1) {
      t.events.update((list) => [item(n, n % 7 === 0), ...list]);
      expect(t.announcer.message()).toBe('');
    }
    t.fire();
    expect(t.announcer.message()).toBe('15 new events, 2 flagged');
  });

  it('stays quiet when nothing arrived', () => {
    const t = setup();
    t.fire();
    expect(t.announcer.message()).toBe('');
  });

  it('changes the text when the same summary comes twice, so it is read again', () => {
    const t = setup();
    t.events.update((list) => [item(2), ...list]);
    t.fire();
    expect(t.announcer.message()).toBe('1 new event, 0 flagged');
    t.events.update((list) => [item(3), ...list]);
    t.fire();
    expect(t.announcer.message()).toBe('1 new event, 0 flagged.');
  });

  it('says "or more" when the feed rolled past the last event it summarised', () => {
    const t = setup();
    t.events.set(Array.from({ length: FEED_SIZE }, (_, i) => item(1000 - i)));
    t.fire();
    expect(t.announcer.message()).toBe(`${FEED_SIZE} or more new events, 0 flagged`);
  });

  it('stops its timer', () => {
    const t = setup();
    t.announcer.stop();
    expect(t.clock.clearInterval).toHaveBeenCalledWith(1);
  });
});
