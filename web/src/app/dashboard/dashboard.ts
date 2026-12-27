import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  InjectionToken,
  PLATFORM_ID,
  RESPONSE_INIT,
  afterNextRender,
  computed,
  effect,
  inject,
  signal,
  untracked,
} from '@angular/core';
import { isPlatformBrowser } from '@angular/common';
import { RouterLink } from '@angular/router';
import { toSignal } from '@angular/core/rxjs-interop';
import { ApiClient } from '../services/api-client';
import { ApiConfig } from '../services/api-config';
import { FeedAnnouncer } from '../services/announcer';
import { FEED_CLOCK, FeedStatus, LiveFeed } from '../services/live-feed';
import { Alerts, FeedEvent, SlimEvent, Stats } from '../services/models';
import { Result } from '../services/results';
import {
  category,
  channel,
  localTimeOfNextUtcMidnight,
  money,
  percent,
  quantile,
  ruleName,
  utcDateTime,
  utcTime,
} from './format';
import { EventDetail } from './event-detail';
import { ScoreChart } from './score-chart';
import { DEGRADED_CACHE_CONTROL } from '../cache-policy';

const ALERTS_SHOWN = 50;
/** How often the browser asks for fresh stats while live (8c-4); the server's copy is in memory,
 * so this costs no Redis commands. */
const STATS_REFRESH_MS = 15_000;
/** Feed states in which a page with no stats yet stops asking: nobody is looking, or the day's
 * caps are spent. */
const NO_STATS_RETRY: ReadonlySet<FeedStatus> = new Set(['paused', 'limit', 'idle', 'no-api']);

/** True on the sample-data view, which plays recorded events (step 8b-5). */
export const SAMPLE_MODE = new InjectionToken<boolean>('SAMPLE_MODE', {
  providedIn: 'root',
  factory: () => false,
});

/** The status light in the hero, from the feed's status. */
const STATUS_LIGHT: Record<FeedStatus, { label: string; tone: string }> = {
  idle: { label: 'Connecting', tone: 'wait' },
  connecting: { label: 'Connecting', tone: 'wait' },
  live: { label: 'Live', tone: 'live' },
  waking: { label: 'Waking up', tone: 'wait' },
  limit: { label: 'Done for today', tone: 'off' },
  full: { label: 'Full right now', tone: 'off' },
  'gave-up': { label: 'Offline', tone: 'off' },
  paused: { label: 'Paused', tone: 'off' },
  'no-api': { label: 'Offline', tone: 'off' },
};

@Component({
  selector: 'app-dashboard',
  imports: [ScoreChart, EventDetail, RouterLink],
  providers: [FeedAnnouncer],
  changeDetection: ChangeDetectionStrategy.OnPush,
  templateUrl: './dashboard.html',
  styleUrl: './dashboard.css',
})
export class Dashboard {
  private readonly api = inject(ApiClient);
  /** Production with no API address (8c-1): known during the server render too, so the
   * first HTML already says so. */
  private readonly noApi = inject(ApiConfig).httpUrl === null;
  /** What an empty tile shows: the loading dots while data may still come, a dash when there is
   * no API and nothing is coming (the review's phone-check note). */
  readonly empty = this.noApi ? '—' : '…';
  readonly feed = inject(LiveFeed);
  private readonly browser = isPlatformBrowser(inject(PLATFORM_ID));
  readonly sample = inject(SAMPLE_MODE);
  readonly announcer = inject(FeedAnnouncer);

  // Rendered on the server and handed to the browser (decision A).
  readonly stats = toSignal(this.api.stats(), { initialValue: null });
  /** The newest stats fetched in the browser while live (8c-4): the server render's copy alone
   * goes stale, and after the demo server sleeps it starts with an empty window, so a visitor
   * would see 0 events scored while events stream in. A failed refresh keeps the last value. */
  private readonly freshStats = signal<Stats | null>(null);
  /** The newest answer to a browser refresh, loaded or not; null until the first refresh. */
  private readonly lastRefresh = signal<Result<Stats> | null>(null);
  /** Set when the browser makes its start-up ask; never on the server, the sample page or with no API. */
  private askedAtStart = false;
  private readonly clock = inject(FEED_CLOCK);
  readonly model = toSignal(this.api.model(), { initialValue: null });
  // Browser only (decision A): the server never asks for alerts.
  private readonly restAlerts = signal<Result<Alerts> | null>(null);
  private readonly now = signal<Date | null>(null);

  readonly money = money;
  readonly utcTime = utcTime;
  readonly percent = percent;
  readonly category = category;
  readonly channel = channel;
  readonly ruleName = ruleName;
  readonly offersSample = OFFERS_SAMPLE;

  /** The event open in the detail panel. */
  readonly selected = signal<SlimEvent | null>(null);
  /** Show only flagged events in the feed table. */
  readonly flaggedOnly = signal(false);
  /** A frozen copy of the feed while the visitor reads it; the socket keeps running. */
  private readonly frozen = signal<FeedEvent[] | null>(null);
  readonly paused = computed(() => this.frozen() !== null);
  readonly selectedFeedId = computed(() => {
    const txn = this.selected()?.txn_id;
    return txn ? (this.feed.events().find((e) => e.event.txn_id === txn)?.id ?? null) : null;
  });

  /** Events and flags received since the page opened, counted from the feed as it moves. */
  readonly arrived = signal({ events: 0, flagged: 0 });

  readonly light = computed(() =>
    this.sample
      ? { label: 'Sample data', tone: 'sample' }
      : STATUS_LIGHT[this.noApi ? 'no-api' : this.feed.status()],
  );

  readonly rows = computed(() => {
    const list = this.frozen() ?? this.feed.events();
    return this.flaggedOnly() ? list.filter((e) => e.event.flagged) : list;
  });

  /** The offline test's alert rate for the combined signal, as context for the live rate. */
  readonly offlineRate = computed(() => {
    const rows = this.modelValue()?.offline_metrics?.rows ?? [];
    return rows.find((r) => r.signal === 'combined')?.alert_rate ?? null;
  });

  readonly statsValue = computed(() => this.freshStats() ?? ok(this.stats()));
  /** What an empty stats tile shows (8c-4 gate): a dash when the newest stats call failed or was
   * refused, so the page never sits on "…" after an error; the dots while an answer may still
   * come (none yet, or the server is waking). The page keeps retrying either way. */
  readonly statsEmpty = computed(() => {
    if (this.noApi) {
      return '—';
    }
    const last = this.lastRefresh() ?? this.stats();
    return last?.kind === 'failed' || last?.kind === 'paused' ? '—' : '…';
  });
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
  readonly notice = computed((): { text: string; retry: boolean; kind: string } | null => {
    if (this.sample) {
      return null;
    }
    if (this.noApi) {
      return { text: NO_API, retry: false, kind: 'no-api' };
    }
    const local = this.now() ? ` (${localTimeOfNextUtcMidnight(this.now()!)} your time)` : '';
    switch (this.feed.status()) {
      case 'limit':
        return {
          text: `Today's demo limit is reached. It starts again at 00:00 UTC${local}.`,
          retry: false,
          kind: 'limit',
        };
      case 'full':
        return { text: 'The demo is full right now.', retry: true, kind: 'full' };
      case 'gave-up':
        return { text: "The demo server didn't answer.", retry: true, kind: 'gave-up' };
      case 'paused':
        return {
          text: 'Paused while this tab is in the background.',
          retry: false,
          kind: 'paused',
        };
      case 'waking':
        return { text: WAKING, retry: false, kind: 'waking' };
      case 'no-api':
        return { text: NO_API, retry: false, kind: 'no-api' };
    }
    const results = [this.stats(), this.restAlerts()];
    if (results.some((r) => r?.kind === 'paused')) {
      return {
        text: `Live data is paused until 00:00 UTC${local}.`,
        retry: false,
        kind: 'rest-paused',
      };
    }
    if (this.feed.status() !== 'live' && results.some((r) => r?.kind === 'waking')) {
      return { text: WAKING, retry: false, kind: 'waking' };
    }
    return null;
  });

  constructor() {
    let statsTimer: unknown = null;
    afterNextRender(() => {
      this.now.set(new Date());
      this.loadAlerts();
      this.feed.connect();
      this.announcer.start(this.feed.events, () => this.feed.status() === 'live');
      if (this.browser && !this.sample && !this.noApi) {
        // The page may be a CDN copy up to 15 minutes old, with that render's stats inside, so
        // ask the API once at start rather than show them until the first tick (ADR-017 D26).
        this.askedAtStart = true;
        this.fetchStats(true);
        statsTimer = this.clock.setInterval(() => this.refreshStats(), STATS_REFRESH_MS);
      }
    });
    inject(DestroyRef).onDestroy(() => {
      this.feed.disconnect();
      this.announcer.stop();
      if (statsTimer !== null) {
        this.clock.clearInterval(statsTimer);
      }
    });
    // Count what arrives: new events sit at the front of the feed, before the last top one.
    // The first events the feed shows (the server's snapshot) happened before the visitor came,
    // so they set the starting point and aren't counted.
    let top: string | null = null;
    let started = false;
    effect(() => {
      const events = this.feed.events();
      if (events.length === 0) {
        top = null;
        return;
      }
      const at = top === null ? events.length : events.findIndex((e) => e.id === top);
      const fresh = !started ? [] : at === -1 ? events : events.slice(0, at);
      started = true;
      top = events[0].id;
      if (fresh.length > 0) {
        const flagged = fresh.filter((e) => e.event.flagged).length;
        this.arrived.update((a) => ({
          events: a.events + fresh.length,
          flagged: a.flagged + flagged,
        }));
      }
    });
    // On the server: if the fetch for stats or the model failed, the CDN keeps this page for
    // 30 s only (8b plan review, change 2).
    const responseInit = inject(RESPONSE_INIT, { optional: true });
    effect(() => {
      const results = [this.stats(), this.model()];
      if (responseInit && results.some((r) => r !== null && r.kind !== 'ok')) {
        setHeader(responseInit, 'Cache-Control', DEGRADED_CACHE_CONTROL);
      }
    });
    // The moment the feed turns live with no stats loaded (the server render's call failed or
    // timed out), ask at once rather than at the next 15 s tick (8c-4 gate).
    let wasLive = false;
    effect(() => {
      const live = this.feed.status() === 'live';
      // Before the start-up ask (`askedAtStart`), going live needs no ask of its own: that ask covers it.
      if (live && !wasLive && this.askedAtStart) {
        if (untracked(() => this.statsValue()) === null) {
          untracked(() => this.refreshStats());
        }
      }
      wasLive = live;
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

  /** Asks for the stats again while the feed is live, and also while nothing has loaded yet
   * (8c-4 gate), except from a paused tab or after the day's limit. Only an answer that loaded
   * replaces what the tiles show. */
  private refreshStats(): void {
    const status = this.feed.status();
    const loaded = this.statsValue() !== null;
    if (status !== 'live' && (loaded || NO_STATS_RETRY.has(status))) {
      return;
    }
    this.fetchStats(false);
  }

  private fetchStats(fresh: boolean): void {
    this.api.stats(fresh).subscribe((result) => {
      this.lastRefresh.set(result);
      if (result.kind === 'ok') {
        this.freshStats.set(result.value);
      }
    });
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

  /** Why an alert was raised, as short labels: each rule, then the model with its score. */
  reasons(e: SlimEvent): { code: string; text: string; model: boolean }[] {
    const rules = e.rule_hits.map((h) => ({ code: h.code, text: ruleName(h.code), model: false }));
    const model = e.flag_reasons.includes('MODEL')
      ? [{ code: 'Model', text: e.anomaly_score.toFixed(3), model: true }]
      : [];
    return [...rules, ...model];
  }

  open(e: SlimEvent): void {
    this.selected.set(e);
  }

  togglePause(): void {
    this.frozen.set(this.frozen() ? null : this.feed.events());
  }

  /** Bar width for a score, on the scale where the model's scores live. */
  scoreWidth(score: number): number {
    return Math.min(100, Math.max(4, ((score - 0.35) / 0.4) * 100));
  }
}

/** Production with no API address (8c-1): nothing to wait for, so no retry. */
const NO_API = "This page can't connect to the demo server right now.";

const WAKING =
  'Waking the demo server. It sleeps when nobody is watching and takes up to a minute.';

/** Notices that offer the sample-data view, because live data isn't coming soon. */
export const OFFERS_SAMPLE = new Set([
  'waking',
  'limit',
  'full',
  'gave-up',
  'rest-paused',
  'no-api',
]);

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
