import { Injectable, Signal, inject, signal } from '@angular/core';
import { FEED_CLOCK, FEED_SIZE } from './live-feed';
import { FeedEvent } from './models';

/** Screen readers hear a summary of the feed at most this often, never each row: at 1.5 events a
 * second, announcing every row would make a screen reader unusable (8b-3 review, item 1). */
export const ANNOUNCE_EVERY_MS = 10_000;

/**
 * Summarises what arrived in the feed since the last summary, for a polite live region:
 * "12 new events, 2 flagged". Says nothing when nothing arrived.
 */
@Injectable()
export class FeedAnnouncer {
  private readonly clock = inject(FEED_CLOCK);
  private readonly _message = signal('');
  private timer: unknown = null;
  private lastSeenId: string | null = null;
  private events: Signal<FeedEvent[]> | null = null;
  private live: () => boolean = () => true;

  readonly message = this._message.asReadonly();

  /** Starts summarising the given feed (newest first). The events already there count as seen.
   * Nothing is announced unless `live()` says the socket is live (8b-4 review, item 1). */
  start(events: Signal<FeedEvent[]>, live: () => boolean = () => true): void {
    this.stop();
    this.events = events;
    this.live = live;
    this.lastSeenId = events()[0]?.id ?? null;
    this.timer = this.clock.setInterval(() => this.tick(), ANNOUNCE_EVERY_MS);
  }

  stop(): void {
    if (this.timer !== null) {
      this.clock.clearInterval(this.timer);
      this.timer = null;
    }
  }

  private tick(): void {
    const events = this.events?.() ?? [];
    if (!this.live()) {
      // Paused, limit, waking: say nothing, and don't save up what arrived for later.
      this.lastSeenId = events[0]?.id ?? this.lastSeenId;
      return;
    }
    const seenAt =
      this.lastSeenId === null ? -1 : events.findIndex((e) => e.id === this.lastSeenId);
    // Not found: the feed rolled past it, or a new pass cleared it, so everything is new.
    const fresh = seenAt === -1 ? events : events.slice(0, seenAt);
    if (fresh.length === 0) {
      return;
    }
    const rolledPast = seenAt === -1 && this.lastSeenId !== null && events.length >= FEED_SIZE;
    this.lastSeenId = events[0].id;
    const flagged = fresh.filter((e) => e.event.flagged).length;
    const noun = fresh.length === 1 ? 'event' : 'events';
    const text = `${fresh.length}${rolledPast ? ' or more' : ''} new ${noun}, ${flagged} flagged`;
    // A live region doesn't repeat text that hasn't changed, so the same summary twice in a row
    // gets a full stop the second time.
    this._message.set(text === this._message() ? `${text}.` : text);
  }
}
