import { Injectable, PLATFORM_ID, computed, inject, signal } from '@angular/core';
import { isPlatformBrowser } from '@angular/common';
import { Observable, of } from 'rxjs';
import { FEED_CLOCK, FEED_SIZE, FeedStatus } from '../services/live-feed';
import { Alerts, FeedEvent, ModelInfo, Stats } from '../services/models';
import { Result } from '../services/results';
import { SAMPLE_EVENTS, SAMPLE_MODEL } from './sample-data';

/** As fast as the live demo's maximum rate (ADR-015). */
export const SAMPLE_INTERVAL_MS = 667;
/** Like the live server's first message (ADR-016 D7). */
export const SAMPLE_SNAPSHOT = 20;
/** Events between the start of playback and the first flagged one: about 5 s at the demo's rate. */
export const SAMPLE_LEAD = 8;
/**
 * The recording starts where the live demo does, at 08:00 UTC on day 14 (step 8c-2), and its
 * first flag comes 140 events in, over 90 s of playback. A visitor who opened the sample to see
 * how it works shouldn't wait that long, so playback starts SAMPLE_LEAD events before the first
 * flagged event, with the 20 before that as the opening snapshot. The stats still cover the
 * whole recording, and the next pass plays it from the beginning.
 */
export const SAMPLE_START = Math.max(
  SAMPLE_SNAPSHOT,
  SAMPLE_EVENTS.findIndex((e) => e.event.flagged) - SAMPLE_LEAD,
);

/**
 * Plays the recorded events in the browser, in place of the live socket, for the sample-data
 * view. It has the same signals and methods as LiveFeed. No network.
 */
@Injectable()
export class SampleFeed {
  private readonly browser = isPlatformBrowser(inject(PLATFORM_ID));
  private readonly clock = inject(FEED_CLOCK);
  private readonly _events = signal<FeedEvent[]>([]);
  private readonly _status = signal<FeedStatus>('idle');
  private readonly _pass = signal(1);
  private next = SAMPLE_START;
  private timer: unknown = null;

  readonly events = this._events.asReadonly();
  readonly status = this._status.asReadonly();
  readonly pass = this._pass.asReadonly();
  readonly simulatedTime = computed(() => this._events()[0]?.event.occurred_at ?? null);

  connect(): void {
    if (!this.browser || this.timer !== null) {
      return;
    }
    if (this._events().length === 0) {
      const from = Math.max(0, this.next - SAMPLE_SNAPSHOT);
      this._events.set(SAMPLE_EVENTS.slice(from, this.next).reverse());
    }
    this._status.set('live');
    this.timer = this.clock.setInterval(() => this.step(), SAMPLE_INTERVAL_MS);
  }

  disconnect(): void {
    if (this.timer !== null) {
      this.clock.clearInterval(this.timer);
      this.timer = null;
    }
  }

  retry(): void {
    this.connect();
  }

  private step(): void {
    if (this.next >= SAMPLE_EVENTS.length) {
      // The end of the recording: start a new pass from the beginning, as the demo does.
      this.next = 0;
      this._pass.update((p) => p + 1);
      this._events.set([]);
    }
    const item = SAMPLE_EVENTS[this.next++];
    // Same rule as LiveFeed: a transaction already in the feed isn't added again.
    this._events.update((list) =>
      list.some((e) => e.event.txn_id === item.event.txn_id)
        ? list
        : [item, ...list].slice(0, FEED_SIZE),
    );
  }
}

/** The REST answers for the sample-data view, worked out from the same recording. */
@Injectable()
export class SampleApi {
  stats(): Observable<Result<Stats>> {
    const events = SAMPLE_EVENTS.map((e) => e.event);
    const flagged = events.filter((e) => e.flagged).length;
    const byReason: Record<string, number> = {};
    const ruleHits: Record<string, number> = {};
    for (const e of events) {
      for (const r of e.flag_reasons) byReason[r] = (byReason[r] ?? 0) + 1;
      for (const h of e.rule_hits) ruleHits[h.code] = (ruleHits[h.code] ?? 0) + 1;
    }
    return of({
      kind: 'ok',
      value: {
        window_events: events.length,
        flagged,
        flag_rate: flagged / events.length,
        by_reason: byReason,
        rule_hits: ruleHits,
        score_buckets: [],
        first_occurred_at: events[0].occurred_at,
        last_occurred_at: events[SAMPLE_START].occurred_at,
        invalid_scored: 0,
        scored_gaps: 0,
        demo_limit_reached: false,
        simulated_time: true,
        pass: 1,
      },
    });
  }

  model(): Observable<Result<ModelInfo>> {
    return of({ kind: 'ok', value: SAMPLE_MODEL });
  }

  alerts(): Observable<Result<Alerts>> {
    const events = SAMPLE_EVENTS.slice(0, SAMPLE_START)
      .map((e) => e.event)
      .filter((e) => e.flagged)
      .reverse();
    return of({ kind: 'ok', value: { count: events.length, events } });
  }
}
