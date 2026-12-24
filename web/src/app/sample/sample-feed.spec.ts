import { PLATFORM_ID } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { firstValueFrom } from 'rxjs';
import { FEED_CLOCK, FEED_SIZE } from '../services/live-feed';
import { SAMPLE_EVENTS, SAMPLE_MODEL } from './sample-data';
import metrics from '../../../../src/fraudsvc/api/offline_metrics.json';
import { SAMPLE_LEAD, SAMPLE_SNAPSHOT, SAMPLE_START, SampleApi, SampleFeed } from './sample-feed';

function setup(platform = 'browser') {
  let step: (() => void) | null = null;
  const clock = {
    now: () => 0,
    setTimeout: vi.fn(),
    clearTimeout: vi.fn(),
    setInterval: vi.fn((fn: () => void) => {
      step = fn;
      return 7;
    }),
    clearInterval: vi.fn(),
  };
  TestBed.configureTestingModule({
    providers: [
      SampleFeed,
      { provide: FEED_CLOCK, useValue: clock },
      { provide: PLATFORM_ID, useValue: platform },
    ],
  });
  return { feed: TestBed.inject(SampleFeed), clock, step: () => step!() };
}

describe('SampleFeed', () => {
  it('starts where the live demo starts, with a 20-event snapshot, newest first', () => {
    const t = setup();
    t.feed.connect();
    const events = t.feed.events();
    expect(events.length).toBe(SAMPLE_SNAPSHOT);
    expect(events[0]).toBe(SAMPLE_EVENTS[SAMPLE_START - 1]);
    // Recorded from the demo's 08:00 UTC start on day 14 (step 8c-2).
    expect(SAMPLE_EVENTS[0].event.occurred_at >= '2026-01-19T08:00:00Z').toBe(true);
    expect(SAMPLE_EVENTS[0].event.occurred_at < '2026-01-19T09:00:00Z').toBe(true);
    expect(t.feed.status()).toBe('live');
  });

  it('shows the first flagged event within a few seconds of playback', () => {
    const t = setup();
    t.feed.connect();
    expect(t.feed.events().some((e) => e.event.flagged)).toBe(false);
    let steps = 0;
    while (!t.feed.events()[0].event.flagged) {
      t.step();
      steps += 1;
    }
    expect(steps).toBeLessThanOrEqual(SAMPLE_LEAD + 1);
    expect(t.feed.status()).toBe('live');
  });

  it('adds one recorded event per step, keeping at most 50', () => {
    const t = setup();
    t.feed.connect();
    for (let i = 0; i < 40; i += 1) t.step();
    expect(t.feed.events().length).toBe(FEED_SIZE);
    expect(t.feed.events()[0]).toBe(SAMPLE_EVENTS[SAMPLE_START + 39]);
  });

  it('never shows a transaction twice, over two full passes', () => {
    // The visual review saw a row twice in full-page captures; the recording has no repeats and
    // the playback adds none.
    expect(new Set(SAMPLE_EVENTS.map((e) => e.event.txn_id)).size).toBe(SAMPLE_EVENTS.length);
    const t = setup();
    t.feed.connect();
    for (let i = 0; i < 2 * SAMPLE_EVENTS.length; i += 1) {
      t.step();
      const ids = t.feed.events().map((e) => e.event.txn_id);
      expect(new Set(ids).size).toBe(ids.length);
    }
  });

  it('starts a new pass at the end of the recording', () => {
    const t = setup();
    t.feed.connect();
    for (let i = SAMPLE_START; i < SAMPLE_EVENTS.length; i += 1) t.step();
    expect(t.feed.pass()).toBe(1);
    t.step();
    expect(t.feed.pass()).toBe(2);
    expect(t.feed.events()).toEqual([SAMPLE_EVENTS[0]]);
  });

  it('does nothing on the server, and stops its timer', () => {
    const server = setup('server');
    server.feed.connect();
    expect(server.feed.events()).toEqual([]);
    TestBed.resetTestingModule();
    const t = setup();
    t.feed.connect();
    t.feed.disconnect();
    expect(t.clock.clearInterval).toHaveBeenCalledWith(7);
  });
});

describe('SampleApi', () => {
  it('works out the stats and alerts from the recording', async () => {
    const api = new SampleApi();
    const stats = await firstValueFrom(api.stats());
    const flagged = SAMPLE_EVENTS.filter((e) => e.event.flagged).length;
    expect(stats.kind === 'ok' && stats.value.flagged).toBe(flagged);
    const alerts = await firstValueFrom(api.alerts());
    expect(alerts.kind === 'ok' && alerts.value.events.every((e) => e.flagged)).toBe(true);
  });
});

describe('the recording', () => {
  it('was made with the model the API serves, to 12 significant digits', () => {
    // The same rule scripts/check_model.py applies to the live model. If the model changes, the
    // sample must be re-recorded from the demo, not left showing an old model (8b-5 review, 6).
    const recorded = Number(SAMPLE_MODEL.threshold.toPrecision(12));
    expect(recorded).toBe(Number(metrics.threshold));
  });
});
