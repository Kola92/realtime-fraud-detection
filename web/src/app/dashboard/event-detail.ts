import {
  ChangeDetectionStrategy,
  Component,
  ElementRef,
  afterNextRender,
  computed,
  input,
  output,
  viewChild,
} from '@angular/core';
import { SlimEvent } from '../services/models';
import { category, channel, money, ruleName, utcDateTime } from './format';

const SCALE_LO = 0.35;
const SCALE_HI = 0.75;

/**
 * One event, explained: what it was, its score against the threshold, and why it was or wasn't
 * flagged. Opened from the feed, the alerts or the chart (step 8b-5).
 */
@Component({
  selector: 'app-event-detail',
  changeDetection: ChangeDetectionStrategy.OnPush,
  host: {
    role: 'dialog',
    'aria-modal': 'false',
    'aria-labelledby': 'detail-h',
    '(document:keydown.escape)': 'close.emit()',
  },
  template: `
    <div class="head">
      <div>
        <p class="eyebrow">{{ when() }}</p>
        <h2 id="detail-h">{{ money(event().amount_minor, event().currency) }}</h2>
      </div>
      <button #closer type="button" class="x" (click)="close.emit()" aria-label="Close the details">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18" /></svg>
      </button>
    </div>

    <p class="verdict" [class.flagged]="event().flagged">
      <span class="chip">{{ event().flagged ? 'Flagged' : 'Not flagged' }}</span>
      {{ verdict() }}
    </p>

    <div class="gauge" aria-hidden="true">
      <div class="track">
        @if (thresholdPct() !== null) {
          <span class="mark" [style.left.%]="thresholdPct()"></span>
        }
        <span class="fill" [class.flagged]="overThreshold()" [style.width.%]="scorePct()"></span>
      </div>
      <div class="scale">
        <span>{{ SCALE_LO.toFixed(2) }}</span><span>{{ SCALE_HI.toFixed(2) }}</span>
      </div>
    </div>
    <p class="score-line">
      Anomaly score <strong>{{ event().anomaly_score.toFixed(3) }}</strong>
      @if (threshold() !== null) {
        against the model's threshold of {{ threshold()!.toFixed(3) }}
      }
    </p>

    <h3>Rules</h3>
    @if (event().rule_hits.length === 0) {
      <p class="muted">No rule fired.</p>
    } @else {
      <ul class="rules">
        @for (h of event().rule_hits; track h.code) {
          <li>
            <span class="sev" [attr.data-sev]="h.severity.toLowerCase()">{{ h.severity }}</span>
            <span
              ><strong>{{ h.code }}</strong> {{ ruleName(h.code) }}<br /><span class="muted">{{
                h.detail
              }}</span></span
            >
          </li>
        }
      </ul>
    }

    <h3>Transaction</h3>
    <dl>
      <dt>Merchant</dt>
      <dd>{{ category(event().merchant_category) }}</dd>
      <dt>Channel</dt>
      <dd>{{ channel(event().channel) }}</dd>
      <dt>Where</dt>
      <dd>{{ event().geo.city }}, {{ event().geo.country }}</dd>
      <dt>Account</dt>
      <dd class="mono">{{ event().account_id }}</dd>
      <dt>Scored in</dt>
      <dd>{{ event().score_latency_ms.toFixed(1) }} ms</dd>
    </dl>
    <p class="muted small">
      Simulated data. The demo never shows whether an event was really fraud.
    </p>
  `,
  styleUrl: './event-detail.css',
})
export class EventDetail {
  readonly event = input.required<SlimEvent>();
  readonly threshold = input<number | null>(null);
  readonly close = output<void>();
  private readonly closer = viewChild<ElementRef<HTMLButtonElement>>('closer');

  constructor() {
    // Move focus into the panel when it opens, so keyboard and screen-reader users land on it.
    afterNextRender(() => this.closer()?.nativeElement.focus());
  }

  readonly money = money;
  readonly category = category;
  readonly channel = channel;
  readonly ruleName = ruleName;

  readonly when = computed(() => `Simulated ${utcDateTime(this.event().occurred_at)}`);
  readonly overThreshold = computed(() => {
    const t = this.threshold();
    return t !== null && this.event().anomaly_score >= t;
  });

  readonly verdict = computed(() => {
    const e = this.event();
    const byModel = e.flag_reasons.includes('MODEL');
    const byRules = e.flag_reasons.includes('RULE') || e.rule_hits.length > 0;
    if (!e.flagged) {
      return 'The score is under the threshold and no rule fired.';
    }
    if (byModel && byRules) {
      return 'Both the model and the rules caught it.';
    }
    return byModel ? 'The model scored it as unusual for this account.' : 'A rule caught it.';
  });

  readonly SCALE_LO = SCALE_LO;
  readonly SCALE_HI = SCALE_HI;

  /** Position on the scale where the model's scores live (0.40 to 0.65 in the recorded demo). */
  private pct(score: number): number {
    return Math.min(100, Math.max(0, ((score - SCALE_LO) / (SCALE_HI - SCALE_LO)) * 100));
  }

  readonly scorePct = computed(() => this.pct(this.event().anomaly_score));
  readonly thresholdPct = computed(() => {
    const t = this.threshold();
    return t === null ? null : this.pct(t);
  });
}
