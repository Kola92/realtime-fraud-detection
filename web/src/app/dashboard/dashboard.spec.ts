import { PLATFORM_ID, RESPONSE_INIT, signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { of } from 'rxjs';
import { ApiClient } from '../services/api-client';
import { ApiConfig } from '../services/api-config';
import { FEED_CLOCK, FeedStatus, LiveFeed } from '../services/live-feed';
import { Alerts, FeedEvent, ModelInfo, SlimEvent, Stats } from '../services/models';
import { Result } from '../services/results';
import { Dashboard, SAMPLE_MODE } from './dashboard';

function event(n: number, extra: Partial<SlimEvent> = {}): SlimEvent {
  return {
    txn_id: `t-${n}`,
    occurred_at: `2026-01-15T12:00:${String(n).padStart(2, '0')}Z`,
    scored_at: `2026-01-15T12:00:${String(n).padStart(2, '0')}Z`,
    account_id: 'acc_000001',
    amount_minor: 125000,
    currency: 'NGN',
    merchant_id: 'm1',
    merchant_category: 'grocery',
    channel: 'card_online',
    geo: { country: 'NG', city: 'Lagos', lat: 6.5, lon: 3.4 },
    rule_hits: [],
    anomaly_score: 0.4,
    flagged: false,
    flag_reasons: [],
    score_latency_ms: n,
    ...extra,
  };
}

const STATS: Stats = {
  window_events: 480,
  flagged: 7,
  flag_rate: 0.0146,
  by_reason: {},
  rule_hits: {},
  score_buckets: [],
  first_occurred_at: '2026-01-15T10:00:00Z',
  last_occurred_at: '2026-01-15T11:59:00Z',
  invalid_scored: 0,
  scored_gaps: 0,
  demo_limit_reached: false,
  simulated_time: true,
  pass: 1,
};

const MODEL = {
  version: '41f859989560',
  threshold: 0.573,
  n_estimators: 200,
  max_samples: 256,
  seed: 42,
  feature_schema_hash: 'x',
  train_start: '2026-01-01',
  validation_start: '2026-01-31',
  test_start: '2026-02-14',
  test_end: '2026-03-05',
  offline_metrics: {
    source: 's',
    threshold: '0.573',
    setup: 's',
    test_events: 281325,
    test_fraud_events: 2937,
    prevalence: 0.0104,
    model_average_precision: 0.83,
    rows: [
      { signal: 'combined', alerts: 3849, alert_rate: 0.01368, precision: 0.6394, recall: 0.8379 },
    ],
    note: 'Synthetic data.',
  },
  metrics_note: '',
} satisfies ModelInfo;

function setup(
  opts: {
    stats?: Result<Stats>;
    model?: Result<ModelInfo>;
    alerts?: Result<Alerts>;
    events?: FeedEvent[];
    status?: FeedStatus;
    pass?: number;
    platform?: string;
    responseInit?: ResponseInit;
    sample?: boolean;
    noApi?: boolean;
  } = {},
) {
  const feed = {
    events: signal(opts.events ?? []),
    status: signal<FeedStatus>(opts.status ?? 'live'),
    pass: signal(opts.pass ?? 1),
    simulatedTime: signal<string | null>(opts.events?.[0]?.event.occurred_at ?? null),
    connect: vi.fn(),
    disconnect: vi.fn(),
    retry: vi.fn(),
  };
  const api = {
    stats: vi.fn(() => of(opts.stats ?? { kind: 'ok' as const, value: STATS })),
    model: vi.fn(() => of(opts.model ?? { kind: 'ok' as const, value: MODEL })),
    alerts: vi.fn(() =>
      of(opts.alerts ?? { kind: 'ok' as const, value: { count: 0, events: [] } }),
    ),
  };
  const clock = {
    now: () => 0,
    setTimeout: vi.fn(),
    clearTimeout: vi.fn(),
    setInterval: vi.fn(() => 1),
    clearInterval: vi.fn(),
  };
  TestBed.configureTestingModule({
    imports: [Dashboard],
    providers: [
      provideRouter([]),
      { provide: PLATFORM_ID, useValue: opts.platform ?? 'browser' },
      { provide: FEED_CLOCK, useValue: clock },
      ...(opts.sample ? [{ provide: SAMPLE_MODE, useValue: true }] : []),
      { provide: LiveFeed, useValue: feed },
      { provide: ApiClient, useValue: api },
      ...(opts.noApi ? [{ provide: ApiConfig, useValue: { httpUrl: null, wsUrl: null } }] : []),
      ...(opts.responseInit ? [{ provide: RESPONSE_INIT, useValue: opts.responseInit }] : []),
    ],
  });
  const fixture = TestBed.createComponent(Dashboard);
  return { fixture, feed, api, clock, el: fixture.nativeElement as HTMLElement };
}

async function render(t: ReturnType<typeof setup>) {
  await t.fixture.whenStable();
  return t.el;
}

const text = (el: Element | null) => el?.textContent?.replace(/\s+/g, ' ').trim() ?? '';

describe('Dashboard', () => {
  describe('cache time of a server render', () => {
    const NORMAL = 'public, s-maxage=300, stale-while-revalidate=600';
    const serverRender = (stats?: Result<Stats>, model?: Result<ModelInfo>) => {
      const responseInit = { headers: new Headers({ 'Cache-Control': NORMAL }) };
      return { responseInit, t: setup({ platform: 'server', responseInit, stats, model }) };
    };

    it('keeps the normal cache time when stats and model loaded', async () => {
      const { responseInit, t } = serverRender();
      await render(t);
      expect(responseInit.headers.get('Cache-Control')).toBe(NORMAL);
    });

    it('drops to 30 s with no stale copy when the stats fetch timed out', async () => {
      const { responseInit, t } = serverRender({ kind: 'waking' });
      await render(t);
      expect(responseInit.headers.get('Cache-Control')).toBe('public, s-maxage=30');
    });

    it('drops to 30 s when only the model fetch got a 429', async () => {
      const { responseInit, t } = serverRender(undefined, { kind: 'paused' });
      await render(t);
      expect(responseInit.headers.get('Cache-Control')).toBe('public, s-maxage=30');
    });
  });

  it('shows the stats tiles and the model card', async () => {
    const el = await render(setup());
    const tiles = [...el.querySelectorAll('.tile')].map(text);
    expect(tiles[0]).toContain('480');
    expect(tiles[1]).toContain('7');
    expect(tiles[2]).toContain('1.46%');
    expect(text(el.querySelector('[aria-labelledby="model-h"]'))).toContain(
      '200 trees, threshold 0.573',
    );
    expect(text(el.querySelector('caption'))).toContain('281325 events');
  });

  describe('stats refresh while live (8c-4)', () => {
    const EMPTY: Stats = { ...STATS, window_events: 0, flagged: 0, flag_rate: 0 };
    const LATER: Stats = { ...STATS, window_events: 44, flagged: 1, flag_rate: 1 / 44 };
    const refresher = (t: ReturnType<typeof setup>) => {
      const calls = t.clock.setInterval.mock.calls as unknown as [() => void, number][];
      return calls.find((c) => c[1] === 15_000)?.[0];
    };

    it('asks for the stats every 15 s while live and shows the newer counts', async () => {
      const t = setup({ stats: { kind: 'ok', value: EMPTY } });
      await render(t);
      expect(text(t.el.querySelector('.tile'))).toContain('0');
      t.api.stats.mockReturnValue(of({ kind: 'ok' as const, value: LATER }));
      refresher(t)!();
      await t.fixture.whenStable();
      const tiles = [...t.el.querySelectorAll('.tile .value')].map(text);
      expect(tiles.slice(0, 3)).toEqual(['44', '1', '2.27%']);
    });

    it('does not ask while the feed is not live', async () => {
      const t = setup({ status: 'paused' });
      await render(t);
      const before = t.api.stats.mock.calls.length;
      refresher(t)!();
      expect(t.api.stats.mock.calls.length).toBe(before);
    });

    it('keeps the last counts when a refresh fails', async () => {
      const t = setup();
      await render(t);
      t.api.stats.mockReturnValue(of({ kind: 'failed' as const, status: 503 }));
      refresher(t)!();
      await t.fixture.whenStable();
      expect(text(t.el.querySelector('.tile .value'))).toBe('480');
    });

    it('shows a dash after a failed stats call, and fills in when a retry loads', async () => {
      const t = setup({ stats: { kind: 'failed', status: 503 }, status: 'connecting' });
      await render(t);
      const values = () => [...t.el.querySelectorAll('.tile .value')].map(text).slice(0, 3);
      expect(values()).toEqual(['—', '—', '—']);
      t.api.stats.mockReturnValue(of({ kind: 'ok' as const, value: LATER }));
      refresher(t)!();
      await t.fixture.whenStable();
      expect(values()).toEqual(['44', '1', '2.27%']);
    });

    it('keeps asking while nothing has loaded, before the feed is live', async () => {
      const t = setup({ stats: { kind: 'waking' }, status: 'waking' });
      await render(t);
      const before = t.api.stats.mock.calls.length;
      refresher(t)!();
      expect(t.api.stats.mock.calls.length).toBe(before + 1);
    });

    it('turns the dots into a dash when a retry fails, and stops from a paused tab', async () => {
      const t = setup({ stats: { kind: 'waking' }, status: 'waking' });
      await render(t);
      t.api.stats.mockReturnValue(of({ kind: 'failed' as const, status: 502 }));
      refresher(t)!();
      await t.fixture.whenStable();
      expect(text(t.el.querySelector('.tile .value'))).toBe('—');
      t.feed.status.set('paused');
      const before = t.api.stats.mock.calls.length;
      refresher(t)!();
      expect(t.api.stats.mock.calls.length).toBe(before);
    });

    it('asks at once when the feed turns live with no stats loaded', async () => {
      const t = setup({ stats: { kind: 'waking' }, status: 'connecting' });
      await render(t);
      t.api.stats.mockReturnValue(of({ kind: 'ok' as const, value: LATER }));
      t.feed.status.set('live');
      await t.fixture.whenStable();
      expect(text(t.el.querySelector('.tile .value'))).toBe('44');
    });

    it('does not ask again on going live when the stats already loaded', async () => {
      const t = setup({ status: 'connecting' });
      await render(t);
      const before = t.api.stats.mock.calls.length;
      t.feed.status.set('live');
      await t.fixture.whenStable();
      expect(t.api.stats.mock.calls.length).toBe(before);
    });

    it("asks once at start, so a cached page's old counts give way before the 15 s tick", async () => {
      const t = setup(); // the server render's stats: 480 events
      t.api.stats.mockReturnValue(of({ kind: 'ok' as const, value: LATER }));
      await render(t);
      const tiles = [...t.el.querySelectorAll('.tile .value')].map(text);
      expect(tiles.slice(0, 3)).toEqual(['44', '1', '2.27%']);
      expect(t.api.stats).toHaveBeenLastCalledWith(true); // past the transfer cache
    });

    for (const status of ['live', 'connecting'] as const) {
      it(`asks exactly once at start with no stats from the server, feed ${status}`, async () => {
        const t = setup({ stats: { kind: 'failed', status: 503 }, status });
        await render(t);
        const fresh = t.api.stats.mock.calls.filter((c) => (c as unknown[])[0] === true);
        expect(fresh.length).toBe(1);
        expect(t.api.stats.mock.calls.length).toBe(2); // the render's own call, then the ask
      });
    }

    it('makes no start-up ask with no API, on the sample page or on the server', async () => {
      for (const opts of [{ noApi: true }, { sample: true }, { platform: 'server' }]) {
        TestBed.resetTestingModule();
        const t = setup(opts);
        await render(t);
        const fresh = t.api.stats.mock.calls.filter((c) => (c as unknown[])[0] === true);
        expect(fresh.length, JSON.stringify(opts)).toBe(0);
      }
    });

    it('starts no refresh with no API, on the sample page or on the server', async () => {
      for (const opts of [{ noApi: true }, { sample: true }, { platform: 'server' }]) {
        TestBed.resetTestingModule();
        const t = setup(opts);
        await render(t);
        expect(refresher(t), JSON.stringify(opts)).toBeUndefined();
      }
    });
  });

  it('uses the stats for the simulated clock until events arrive', async () => {
    const el = await render(setup());
    expect(text(el.querySelector('.clock'))).toContain('2026-01-15 11:59 UTC');
  });

  it('lists the feed newest first, marks flagged rows, and computes scoring time', async () => {
    const events = [3, 2, 1].map((n) => ({ id: `${n}-0`, event: event(n, { flagged: n === 2 }) }));
    const el = await render(setup({ events }));
    const rows = [...el.querySelectorAll('[aria-labelledby="feed-h"] tbody tr')];
    expect(rows.map((r) => text(r.querySelector('td')))).toEqual([
      '12:00:03',
      '12:00:02',
      '12:00:01',
    ]);
    expect(rows.map((r) => r.classList.contains('flagged'))).toEqual([false, true, false]);
    expect(text(el.querySelectorAll('.tile')[3])).toContain('last 3 events');
    expect(text(el.querySelectorAll('.tile')[3])).toContain('2.0 ms');
    expect(text(el.querySelectorAll('.tile')[3])).toContain('p99 3.0 ms');
    expect(text(el.querySelector('.clock'))).toContain('2026-01-15 12:00 UTC');
  });

  it('merges live flagged events with the REST alerts, without repeats', async () => {
    const live = [
      {
        id: '9-0',
        event: event(9, {
          flagged: true,
          rule_hits: [{ code: 'R002', severity: 'high', detail: '' }],
        }),
      },
    ];
    const rest = [
      event(9, { flagged: true }),
      event(5, { flagged: true, flag_reasons: ['MODEL'], anomaly_score: 0.61 }),
    ];
    const el = await render(
      setup({ events: live, alerts: { kind: 'ok', value: { count: 2, events: rest } } }),
    );
    const items = [...el.querySelectorAll('.alerts li')].map(text);
    expect(items.length).toBe(2);
    expect(items[0]).toContain('R002 Impossible travel');
    expect(items[1]).toContain('Model 0.610');
  });

  it.each<[FeedStatus, string, boolean]>([
    ['limit', "Today's demo limit is reached. It starts again at 00:00 UTC", false],
    ['full', 'The demo is full right now.', true],
    ['gave-up', "The demo server didn't answer.", true],
    ['paused', 'Paused while this tab is in the background.', false],
    ['waking', 'Waking the demo server.', false],
    ['no-api', "This page can't connect to the demo server right now.", false],
  ])('shows the %s line', async (status, line, button) => {
    const t = setup({ status });
    const el = await render(t);
    expect(text(el.querySelector('.notice'))).toContain(line);
    const retry = el.querySelector<HTMLButtonElement>('.notice button');
    expect(retry !== null).toBe(button);
    if (retry) {
      retry.click();
      expect(t.feed.retry).toHaveBeenCalled();
    }
  });

  it('says live data is paused when REST answers 429, and still renders the page', async () => {
    const el = await render(setup({ stats: { kind: 'paused' }, status: 'connecting' }));
    expect(text(el.querySelector('.notice'))).toContain('Live data is paused until 00:00 UTC');
    // A refused stats call shows a dash, not the loading dots (8c-4 gate).
    expect(text(el.querySelectorAll('.tile')[0])).toContain('—');
    expect(el.querySelector('[aria-labelledby="model-h"] p')).not.toBeNull();
  });

  it('shows the waking line when the server render timed out and the socket is not live yet', async () => {
    const el = await render(setup({ stats: { kind: 'waking' }, status: 'connecting' }));
    expect(text(el.querySelector('.notice'))).toContain('Waking the demo server.');
  });

  it('drops the waking line once the socket is live, though the server render timed out', async () => {
    const el = await render(setup({ stats: { kind: 'waking' }, status: 'live' }));
    expect(el.querySelector('.notice')).toBeNull();
  });

  it('shows no line while the feed is live and REST is fine', async () => {
    const el = await render(setup());
    expect(el.querySelector('.notice')).toBeNull();
  });

  it('shows the replay badge from the second pass on', async () => {
    expect(text((await render(setup({ pass: 1 }))).querySelector('.badge'))).toBe('');
    TestBed.resetTestingModule();
    expect(text((await render(setup({ pass: 3 }))).querySelector('.badge'))).toBe('Replay 3');
  });

  it('draws one dot per feed event and the threshold line', async () => {
    const events = [2, 1].map((n) => ({ id: `${n}-0`, event: event(n) }));
    const el = await render(setup({ events }));
    expect(el.querySelectorAll('app-score-chart circle').length).toBe(2);
    expect(el.querySelector('app-score-chart line.threshold')).not.toBeNull();
    expect(text(el.querySelector('figcaption'))).toContain('threshold, 0.573');
  });

  it('opens the socket and fetches alerts in the browser only', async () => {
    const browser = setup();
    await render(browser);
    expect(browser.feed.connect).toHaveBeenCalled();
    expect(browser.api.alerts).toHaveBeenCalled();
    TestBed.resetTestingModule();
    const server = setup({ platform: 'server' });
    await render(server);
    expect(server.api.alerts).not.toHaveBeenCalled();
  });
  it('marks a flagged row with the word Flagged, not colour alone', async () => {
    const events = [2, 1].map((n) => ({ id: `${n}-0`, event: event(n, { flagged: n === 2 }) }));
    const el = await render(setup({ events }));
    const rows = [...el.querySelectorAll('[aria-labelledby="feed-h"] tbody tr')];
    expect(text(rows[0])).toContain('Flagged');
    expect(text(rows[1])).not.toContain('Flagged');
  });

  it('formats each amount in its own currency', async () => {
    const events = [
      { id: '2-0', event: event(2, { amount_minor: 125000, currency: 'NGN' }) },
      { id: '1-0', event: event(1, { amount_minor: 4599, currency: 'GBP' }) },
    ];
    const el = await render(setup({ events }));
    const amounts = [...el.querySelectorAll('[aria-labelledby="feed-h"] tbody td.num')].map(text);
    expect(amounts).toEqual(['₦1,250.00', '£45.99']);
  });

  it('shows only flagged events when asked, and all again', async () => {
    const events = [3, 2, 1].map((n) => ({ id: `${n}-0`, event: event(n, { flagged: n === 2 }) }));
    const t = setup({ events });
    const el = await render(t);
    const [all, flagged] = [...el.querySelectorAll<HTMLButtonElement>('.seg button')];
    flagged.click();
    await t.fixture.whenStable();
    expect(el.querySelectorAll('[aria-labelledby="feed-h"] tbody tr').length).toBe(1);
    all.click();
    await t.fixture.whenStable();
    expect(el.querySelectorAll('[aria-labelledby="feed-h"] tbody tr').length).toBe(3);
  });

  it('freezes the table while paused, and catches up on resume', async () => {
    const t = setup({ events: [{ id: '1-0', event: event(1) }] });
    const el = await render(t);
    const pause = el.querySelector<HTMLButtonElement>('.tools > .btn')!;
    pause.click();
    t.feed.events.set([
      { id: '2-0', event: event(2) },
      { id: '1-0', event: event(1) },
    ]);
    await t.fixture.whenStable();
    expect(el.querySelectorAll('[aria-labelledby="feed-h"] tbody tr').length).toBe(1);
    expect(text(pause)).toBe('Resume');
    pause.click();
    await t.fixture.whenStable();
    expect(el.querySelectorAll('[aria-labelledby="feed-h"] tbody tr').length).toBe(2);
  });

  it('opens the details of a clicked event, and closes them', async () => {
    const events = [
      {
        id: '1-0',
        event: event(1, {
          flagged: true,
          flag_reasons: ['RULE'],
          rule_hits: [{ code: 'R001', severity: 'HIGH', detail: '6 prior txns in 1h' }],
        }),
      },
    ];
    const t = setup({ events });
    const el = await render(t);
    el.querySelector<HTMLButtonElement>('.row-btn')!.click();
    await t.fixture.whenStable();
    const detail = el.querySelector('app-event-detail');
    expect(text(detail)).toContain('R001 Velocity burst');
    expect(text(detail)).toContain('A rule caught it.');
    expect(text(detail)).toContain("against the model's threshold of 0.573");
    el.querySelector<HTMLButtonElement>('app-event-detail .x')!.click();
    await t.fixture.whenStable();
    expect(el.querySelector('app-event-detail')).toBeNull();
  });

  it('counts events and flags that arrive after the page opened', async () => {
    const t = setup({ events: [{ id: '1-0', event: event(1) }] });
    const el = await render(t);
    expect(text(el.querySelectorAll('.tile')[0])).toContain('in the latest window');
    t.feed.events.set([
      { id: '3-0', event: event(3, { flagged: true }) },
      { id: '2-0', event: event(2) },
      { id: '1-0', event: event(1) },
    ]);
    await t.fixture.whenStable();
    expect(text(el.querySelectorAll('.tile')[0])).toContain('+2 since you arrived');
    expect(text(el.querySelectorAll('.tile')[1])).toContain('+1 since you arrived');
  });

  it('labels the flag rate with its window and the offline rate', async () => {
    const el = await render(setup());
    expect(text(el.querySelectorAll('.tile')[2])).toContain(
      'last 480 events · 1.37% in offline tests',
    );
  });

  it('offers the sample data while the demo server wakes', async () => {
    const el = await render(setup({ status: 'waking' }));
    expect(el.querySelector('.notice a')?.getAttribute('href')).toBe('/sample');
  });

  it.each(['server', 'browser'])(
    'on the %s, says it cannot connect, offers the sample and says Offline when there is no API (8c-1)',
    async (platform) => {
      const el = await render(
        setup({ noApi: true, platform, status: 'idle', stats: { kind: 'failed', status: 0 } }),
      );
      expect(text(el.querySelector('.notice'))).toContain(
        "This page can't connect to the demo server right now.",
      );
      expect(el.querySelector('.notice button')).toBeNull();
      expect(el.querySelector('.notice a')?.getAttribute('href')).toBe('/sample');
      expect(text(el.querySelector('.status'))).toBe('Offline');
      // Nothing is coming, so the tiles show a dash, not the loading dots.
      const values = [...el.querySelectorAll('.tile .value')].map(text);
      expect(values).toEqual(['—', '—', '—', '—']);
    },
  );

  it('keeps the loading dots in the tiles while the demo server wakes', async () => {
    const el = await render(setup({ status: 'waking', stats: { kind: 'waking' } }));
    const values = [...el.querySelectorAll('.tile .value')].map(text);
    expect(values).toEqual(['…', '…', '…', '…']);
  });

  it('keeps the sample label on /sample even with no API', async () => {
    const el = await render(setup({ noApi: true, sample: true }));
    expect(el.querySelector('.notice')).toBeNull();
    expect(text(el.querySelector('.status'))).toBe('Sample data');
  });

  it('labels the sample-data view and shows no notice there', async () => {
    const el = await render(setup({ sample: true, status: 'waking' }));
    expect(text(el.querySelector('.sample-banner'))).toContain('Sample data.');
    expect(text(el.querySelector('.status'))).toBe('Sample data');
    expect(el.querySelector('.notice')).toBeNull();
  });

  it('shows the live light when the socket is live', async () => {
    const el = await render(setup());
    expect(text(el.querySelector('.status'))).toBe('Live');
  });

  it('keeps the sample label for the whole visit, with nothing to dismiss it', async () => {
    const t = setup({ sample: true, events: [{ id: '1-0', event: event(1) }] });
    const el = await render(t);
    const banner = () => el.querySelector('.sample-banner');
    expect(banner()?.querySelector('button')).toBeNull();
    // A full playback pass: the feed clears and starts again.
    t.feed.pass.set(2);
    t.feed.events.set([]);
    await t.fixture.whenStable();
    t.feed.events.set([{ id: '2-0', event: event(2) }]);
    await t.fixture.whenStable();
    expect(text(banner())).toContain('Sample data.');
    expect(text(el.querySelector('.status'))).toBe('Sample data');
  });

  describe('the detail panel as a dialog', () => {
    async function openFromRow() {
      const t = setup({ events: [{ id: '1-0', event: event(1) }] });
      const el = await render(t);
      const opener = el.querySelector<HTMLButtonElement>('.row-btn')!;
      document.body.appendChild(t.fixture.nativeElement);
      opener.focus();
      opener.click();
      await t.fixture.whenStable();
      return { t, el, opener, dialog: el.querySelector<HTMLElement>('app-event-detail')! };
    }

    it('is a modal dialog named by its heading, and takes focus', async () => {
      const { dialog } = await openFromRow();
      expect(dialog.getAttribute('role')).toBe('dialog');
      expect(dialog.getAttribute('aria-modal')).toBe('true');
      const heading = dialog.querySelector(`#${dialog.getAttribute('aria-labelledby')}`);
      expect(heading?.tagName).toBe('H2');
      expect(document.activeElement).toBe(dialog.querySelector('.x'));
    });

    it('keeps Tab inside the panel', async () => {
      const { dialog } = await openFromRow();
      const close = dialog.querySelector<HTMLButtonElement>('.x')!;
      close.focus();
      const tab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
      close.dispatchEvent(tab);
      expect(tab.defaultPrevented).toBe(true);
      expect(document.activeElement).toBe(close);
      const back = new KeyboardEvent('keydown', {
        key: 'Tab',
        shiftKey: true,
        bubbles: true,
        cancelable: true,
      });
      close.dispatchEvent(back);
      expect(back.defaultPrevented).toBe(true);
      expect(document.activeElement).toBe(close);
    });

    it('gives focus back to the row that opened it when it closes', async () => {
      const { t, el, opener } = await openFromRow();
      el.querySelector<HTMLButtonElement>('app-event-detail .x')!.click();
      await t.fixture.whenStable();
      expect(el.querySelector('app-event-detail')).toBeNull();
      expect(document.activeElement).toBe(opener);
    });

    it('closes with Escape', async () => {
      const { t, el } = await openFromRow();
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
      await t.fixture.whenStable();
      expect(el.querySelector('app-event-detail')).toBeNull();
    });
  });
});
