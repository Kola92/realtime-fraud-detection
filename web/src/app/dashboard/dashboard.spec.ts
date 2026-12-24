import { PLATFORM_ID, RESPONSE_INIT, signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { of } from 'rxjs';
import { ApiClient } from '../services/api-client';
import { FeedStatus, LiveFeed } from '../services/live-feed';
import { Alerts, FeedEvent, ModelInfo, SlimEvent, Stats } from '../services/models';
import { Result } from '../services/results';
import { Dashboard } from './dashboard';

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
  TestBed.configureTestingModule({
    imports: [Dashboard],
    providers: [
      { provide: PLATFORM_ID, useValue: opts.platform ?? 'browser' },
      { provide: LiveFeed, useValue: feed },
      { provide: ApiClient, useValue: api },
      ...(opts.responseInit ? [{ provide: RESPONSE_INIT, useValue: opts.responseInit }] : []),
    ],
  });
  const fixture = TestBed.createComponent(Dashboard);
  return { fixture, feed, api, el: fixture.nativeElement as HTMLElement };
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
    expect(text(el.querySelectorAll('.tile')[3])).toContain('p50 2.0 ms · p99 3.0 ms');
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
    expect(items[0]).toContain('R002');
    expect(items[1]).toContain('model 0.610');
  });

  it.each<[FeedStatus, string, boolean]>([
    ['limit', "Today's demo limit is reached. It starts again at 00:00 UTC", false],
    ['full', 'The demo is full right now.', true],
    ['gave-up', "The demo server didn't answer.", true],
    ['paused', 'Paused while this tab is in the background.', false],
    ['waking', 'Waking the demo server.', false],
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
    expect(text(el.querySelectorAll('.tile')[0])).toContain('…');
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
});
