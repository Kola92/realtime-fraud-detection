import { ChangeDetectionStrategy, Component, computed, input } from '@angular/core';
import { FeedEvent } from '../services/models';

const W = 600;
const H = 160;
const PAD = 8;

/** Anomaly scores of the feed's events, oldest left, with the model's threshold. Hand-written
 * SVG, no chart library (step 8b plan, section 4). */
@Component({
  selector: 'app-score-chart',
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <figure>
      <svg [attr.viewBox]="'0 0 ' + width + ' ' + height" role="img" [attr.aria-label]="label()">
        @if (thresholdY() !== null) {
          <line class="threshold" [attr.x1]="pad" [attr.x2]="width - pad"
                [attr.y1]="thresholdY()" [attr.y2]="thresholdY()" />
        }
        @for (p of points(); track p.id) {
          <circle [attr.cx]="p.x" [attr.cy]="p.y" r="3.5" [class.flagged]="p.flagged" />
        }
      </svg>
      <figcaption>{{ label() }}</figcaption>
    </figure>
  `,
  styles: `
    svg { width: 100%; height: auto; display: block; }
    circle { fill: var(--muted); }
    circle.flagged { fill: var(--alert); }
    .threshold { stroke: var(--alert); stroke-dasharray: 4 4; stroke-width: 1; }
    figcaption { font-size: 0.85rem; color: var(--muted-text); }
  `,
})
export class ScoreChart {
  readonly events = input.required<FeedEvent[]>();
  readonly threshold = input<number | null>(null);
  readonly width = W;
  readonly height = H;
  readonly pad = PAD;

  private readonly domain = computed(() => {
    const scores = this.events().map((e) => e.event.anomaly_score);
    const t = this.threshold();
    const all = t === null ? scores : [...scores, t];
    if (all.length === 0) {
      return { lo: 0, hi: 1 };
    }
    const lo = Math.min(...all) - 0.02;
    const hi = Math.max(...all) + 0.02;
    return { lo, hi: hi > lo ? hi : lo + 1 };
  });

  private y(score: number): number {
    const { lo, hi } = this.domain();
    return PAD + (1 - (score - lo) / (hi - lo)) * (H - 2 * PAD);
  }

  readonly points = computed(() => {
    const oldestFirst = [...this.events()].reverse();
    const step = oldestFirst.length > 1 ? (W - 2 * PAD) / (oldestFirst.length - 1) : 0;
    return oldestFirst.map((e, i) => ({
      id: e.id,
      x: PAD + i * step,
      y: this.y(e.event.anomaly_score),
      flagged: e.event.flagged,
    }));
  });

  readonly thresholdY = computed(() => {
    const t = this.threshold();
    return t === null ? null : this.y(t);
  });

  readonly label = computed(() => {
    const n = this.events().length;
    const flagged = this.events().filter((e) => e.event.flagged).length;
    const t = this.threshold();
    return (
      `Anomaly scores of the last ${n} events, ${flagged} flagged` +
      (t === null ? '' : `; the dashed line is the model's threshold, ${t.toFixed(3)}`)
    );
  });
}
