import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  ElementRef,
  afterNextRender,
  computed,
  inject,
  input,
  output,
  signal,
} from '@angular/core';
import { FeedEvent } from '../services/models';

/** Width before the browser measures the chart (the server render), and its fixed height. */
const W = 640;
const H = 200;
const PAD_X = 10;
const PAD_Y = 14;

/** Anomaly scores of the feed's events, oldest left, with the model's threshold and the band
 * above it shaded. Hand-written SVG, no chart library (step 8b plan, section 4). A dot can be
 * clicked to open that event; the feed table offers the same with the keyboard. */
@Component({
  selector: 'app-score-chart',
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <figure>
      <svg [attr.viewBox]="'0 0 ' + width() + ' ' + height" role="img" [attr.aria-label]="label()">
        @if (events().length === 0) {
          <text class="waiting" [attr.x]="width() / 2" [attr.y]="height / 2" text-anchor="middle">
            Waiting for the first events
          </text>
        }
        @if (thresholdY() !== null) {
          <rect class="band" x="0" y="0" [attr.width]="width()" [attr.height]="thresholdY()" />
          <line
            class="threshold"
            [attr.x1]="0"
            [attr.x2]="width()"
            [attr.y1]="thresholdY()"
            [attr.y2]="thresholdY()"
          />
        }
        @if (path()) {
          <path class="trace" [attr.d]="path()" />
        }
        @for (p of points(); track p.id) {
          <circle
            [attr.cx]="p.x"
            [attr.cy]="p.y"
            [attr.r]="p.flagged ? 6 : 4"
            [class.flagged]="p.flagged"
            [class.selected]="p.id === selectedId()"
            (click)="select.emit(p.item)"
          >
            <title>{{ p.title }}</title>
          </circle>
        }
      </svg>
      <figcaption>
        <span class="key"><i class="k-dot"></i>Event</span>
        <span class="key"><i class="k-dot flagged"></i>Flagged</span>
        <span class="key"><i class="k-line"></i>Model threshold</span>
        <span class="visually-hidden">{{ label() }}</span>
      </figcaption>
    </figure>
  `,
  host: { style: 'display: block' },
  styles: `
    figure {
      margin: 0;
    }
    svg {
      width: 100%;
      height: 200px;
      display: block;
      overflow: visible;
    }
    .waiting {
      fill: var(--text-2);
      font-size: 14px;
    }
    .band {
      fill: var(--alert-soft);
      opacity: 0.55;
    }
    .threshold {
      stroke: var(--alert);
      stroke-dasharray: 6 5;
      stroke-width: 1.5;
      vector-effect: non-scaling-stroke;
    }
    .trace {
      fill: none;
      stroke: var(--dot);
      stroke-opacity: 0.35;
      stroke-width: 1.25;
      vector-effect: non-scaling-stroke;
    }
    circle {
      fill: var(--dot);
      cursor: pointer;
      transition: r 0.15s;
      animation: pop 0.35s ease-out;
    }
    circle.flagged {
      fill: var(--alert);
      stroke: var(--surface);
      stroke-width: 2;
      vector-effect: non-scaling-stroke;
    }
    circle.selected {
      stroke: var(--text);
      stroke-width: 2.5;
      vector-effect: non-scaling-stroke;
    }
    circle:hover {
      r: 7;
    }
    @keyframes pop {
      from {
        opacity: 0;
      }
    }
    figcaption {
      display: flex;
      flex-wrap: wrap;
      gap: 1rem;
      margin-top: 0.6rem;
      font-size: 0.82rem;
      color: var(--text-2);
    }
    .key {
      display: inline-flex;
      align-items: center;
      gap: 0.4rem;
    }
    .k-dot {
      width: 9px;
      height: 9px;
      border-radius: 50%;
      background: var(--dot);
    }
    .k-dot.flagged {
      background: var(--alert);
    }
    .k-line {
      width: 18px;
      border-top: 2px dashed var(--alert);
    }
  `,
})
export class ScoreChart {
  readonly events = input.required<FeedEvent[]>();
  readonly threshold = input<number | null>(null);
  readonly selectedId = input<string | null>(null);
  readonly select = output<FeedEvent>();
  readonly height = H;
  /** The chart's real width in pixels, so one unit of the drawing is one pixel on screen and the
   * dots stay round (a stretched drawing made them ovals on wide screens). */
  readonly width = signal(W);

  constructor() {
    const host = inject<ElementRef<HTMLElement>>(ElementRef);
    const destroyRef = inject(DestroyRef);
    afterNextRender(() => {
      const el = host.nativeElement;
      const measure = () => {
        const w = Math.round(el.getBoundingClientRect().width);
        if (w > 0) {
          this.width.set(w);
        }
      };
      measure();
      if (typeof ResizeObserver !== 'undefined') {
        const observer = new ResizeObserver(measure);
        observer.observe(el);
        destroyRef.onDestroy(() => observer.disconnect());
      }
    });
  }

  private readonly domain = computed(() => {
    const scores = this.events().map((e) => e.event.anomaly_score);
    const t = this.threshold();
    const all = t === null ? scores : [...scores, t];
    if (all.length === 0) {
      return { lo: 0, hi: 1 };
    }
    const lo = Math.min(...all) - 0.03;
    const hi = Math.max(...all) + 0.03;
    return { lo, hi: hi > lo ? hi : lo + 1 };
  });

  private y(score: number): number {
    const { lo, hi } = this.domain();
    return PAD_Y + (1 - (score - lo) / (hi - lo)) * (H - 2 * PAD_Y);
  }

  readonly points = computed(() => {
    const oldestFirst = [...this.events()].reverse();
    const w = this.width();
    const step = oldestFirst.length > 1 ? (w - 2 * PAD_X) / (oldestFirst.length - 1) : 0;
    return oldestFirst.map((e, i) => ({
      id: e.id,
      item: e,
      x: PAD_X + i * step,
      y: this.y(e.event.anomaly_score),
      flagged: e.event.flagged,
      title: `${e.event.occurred_at.slice(11, 19)} UTC, score ${e.event.anomaly_score.toFixed(3)}${
        e.event.flagged ? ', flagged' : ''
      }`,
    }));
  });

  readonly path = computed(() => {
    const pts = this.points();
    return pts.length > 1
      ? pts.map((p, i) => `${i === 0 ? 'M' : 'L'}${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' ')
      : null;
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
