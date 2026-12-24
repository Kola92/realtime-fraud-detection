import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  PLATFORM_ID,
  RESPONSE_INIT,
  afterNextRender,
  computed,
  effect,
  inject,
  signal,
} from '@angular/core';
import { isPlatformBrowser } from '@angular/common';
import { toSignal } from '@angular/core/rxjs-interop';
import { ApiClient } from '../services/api-client';
import { LiveFeed } from '../services/live-feed';
import { Alerts, SlimEvent } from '../services/models';
import { Result } from '../services/results';
import {
  localTimeOfNextUtcMidnight,
  money,
  percent,
  quantile,
  utcDateTime,
  utcTime,
} from './format';
import { ScoreChart } from './score-chart';
import { DEGRADED_CACHE_CONTROL } from '../cache-policy';

const ALERTS_SHOWN = 50;

@Component({
  selector: 'app-dashboard',
  imports: [ScoreChart],
  changeDetection: ChangeDetectionStrategy.OnPush,
  templateUrl: './dashboard.html',
  styleUrl: './dashboard.css',
})
export class Dashboard {
  private readonly api = inject(ApiClient);
  readonly feed = inject(LiveFeed);
  private readonly browser = isPlatformBrowser(inject(PLATFORM_ID));

  // Rendered on the server and handed to the browser (decision A).
  readonly stats = toSignal(this.api.stats(), { initialValue: null });
  readonly model = toSignal(this.api.model(), { initialValue: null });
  // Browser only (decision A): the server never asks for alerts.
  private readonly restAlerts = signal<Result<Alerts> | null>(null);
  private readonly now = signal<Date | null>(null);

  readonly money = money;
  readonly utcTime = utcTime;
  readonly percent = percent;

  readonly statsValue = computed(() => ok(this.stats()));
  readonly modelValue = computed(() => ok(this.model()));
  readonly threshold = computed(() => this.modelValue()?.threshold ?? null);

  /** Newest first: flagged live events, then the REST alerts, without repeats, at most 50. */
  readonly alerts = computed(() => {
    const seen = new Set<string>();
    const out: SlimEvent[] = [];
    const live = this.feed
      .events()
      .map((e) => e.event)
      .filter((e) => e.flagged);
    for (const e of [...live, ...(ok(this.restAlerts())?.events ?? [])]) {
      if (!seen.has(e.txn_id)) {
        seen.add(e.txn_id);
        out.push(e);
      }
    }
    return out.slice(0, ALERTS_SHOWN);
  });

  /** Scoring time from the feed's own events, since /stats doesn't carry it (8b-2 review). */
  readonly latency = computed(() => {
    const ms = this.feed.events().map((e) => e.event.score_latency_ms);
    return { n: ms.length, p50: quantile(ms, 0.5), p99: quantile(ms, 0.99) };
  });

  readonly simulatedClock = computed(() => {
    const t = this.feed.simulatedTime() ?? this.statsValue()?.last_occurred_at ?? null;
    return t ? utcDateTime(t) : null;
  });

  readonly replay = computed(() => Math.max(this.feed.pass(), this.statsValue()?.pass ?? 1));

  /** The one line that says why live data isn't flowing, if it isn't. */
  readonly notice = computed((): { text: string; retry: boolean } | null => {
    const local = this.now() ? ` (${localTimeOfNextUtcMidnight(this.now()!)} your time)` : '';
    switch (this.feed.status()) {
      case 'limit':
        return {
          text: `Today's demo limit is reached. It starts again at 00:00 UTC${local}.`,
          retry: false,
        };
      case 'full':
        return { text: 'The demo is full right now.', retry: true };
      case 'gave-up':
        return { text: "The demo server didn't answer.", retry: true };
      case 'paused':
        return { text: 'Paused while this tab is in the background.', retry: false };
      case 'waking':
        return { text: WAKING, retry: false };
    }
    const results = [this.stats(), this.restAlerts()];
    if (results.some((r) => r?.kind === 'paused')) {
      return { text: `Live data is paused until 00:00 UTC${local}.`, retry: false };
    }
    if (this.feed.status() !== 'live' && results.some((r) => r?.kind === 'waking')) {
      return { text: WAKING, retry: false };
    }
    return null;
  });

  constructor() {
    afterNextRender(() => {
      this.now.set(new Date());
      this.loadAlerts();
      this.feed.connect();
    });
    inject(DestroyRef).onDestroy(() => this.feed.disconnect());
    // On the server: if the fetch for stats or the model failed, the CDN keeps this page for
    // 30 s only (8b plan review, change 2).
    const responseInit = inject(RESPONSE_INIT, { optional: true });
    effect(() => {
      const results = [this.stats(), this.model()];
      if (responseInit && results.some((r) => r !== null && r.kind !== 'ok')) {
        setHeader(responseInit, 'Cache-Control', DEGRADED_CACHE_CONTROL);
      }
    });
    // A new pass clears the alerts taken from REST; the reader cleared its window too.
    let pass = 1;
    effect(() => {
      const next = this.feed.pass();
      if (next !== pass) {
        pass = next;
        this.restAlerts.set(null);
      }
    });
  }

  retry(): void {
    this.feed.retry();
    if (this.restAlerts()?.kind !== 'ok') {
      this.loadAlerts();
    }
  }

  private loadAlerts(): void {
    if (!this.browser) {
      return;
    }
    this.api.alerts().subscribe((result) => this.restAlerts.set(result));
  }

  isFlagged(e: SlimEvent): boolean {
    return e.flagged;
  }

  reasons(e: SlimEvent): string {
    const rules = e.rule_hits.map((h) => h.code);
    const model = e.flag_reasons.includes('MODEL') ? [`model ${e.anomaly_score.toFixed(3)}`] : [];
    return [...rules, ...model].join(', ') || 'none';
  }
}

const WAKING =
  'Waking the demo server. It sleeps when nobody is watching and takes up to a minute.';

function setHeader(init: ResponseInit, name: string, value: string): void {
  if (init.headers instanceof Headers) {
    init.headers.set(name, value);
  } else {
    init.headers = { ...(init.headers as Record<string, string> | undefined), [name]: value };
  }
}

function ok<T>(result: Result<T> | null): T | null {
  return result?.kind === 'ok' ? result.value : null;
}
