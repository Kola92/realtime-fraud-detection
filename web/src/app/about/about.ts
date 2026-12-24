import { ChangeDetectionStrategy, Component } from '@angular/core';
import { RouterLink } from '@angular/router';

/** How the demo works, for a visitor who wants more than the dashboard (step 8b-5). */
@Component({
  selector: 'app-about',
  imports: [RouterLink],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <section class="intro">
      <p class="eyebrow">How it works</p>
      <h1>From a simulated payment to a fraud alert, in milliseconds</h1>
      <p class="lead">
        A generator invents realistic banking traffic, with fraud scenarios mixed in. Each event
        goes through a stream, gets scored by eight rules and a machine-learning model, and lands on
        the dashboard while you watch.
      </p>
    </section>

    <ol class="steps">
      @for (s of steps; track s.title; let i = $index) {
        <li>
          <span class="n">{{ i + 1 }}</span>
          <h2>{{ s.title }}</h2>
          <p>{{ s.text }}</p>
          <p class="tech">{{ s.tech }}</p>
        </li>
      }
    </ol>

    <section class="two">
      <div class="card">
        <h2>What gets flagged</h2>
        <p>
          Rules catch known patterns: bursts of payments, impossible travel, card testing, account
          takeover, draining an account. The model, an Isolation Forest, catches what's unusual for
          that account even when no rule fires.
        </p>
      </div>
      <div class="card">
        <h2>What's simulated</h2>
        <p>
          Everything. Accounts, merchants and payments are invented from a fixed seed. No real card
          or account data is used, and the page never shows whether an event was really fraud.
        </p>
      </div>
    </section>

    <p class="cta">
      <a class="btn" routerLink="/">Open the dashboard</a>
      <a class="btn ghost" routerLink="/sample">See it with sample data</a>
    </p>
  `,
  styles: `
    :host {
      display: block;
      max-width: 1000px;
      margin: 0 auto;
      padding: 2.5rem 1.25rem 3rem;
    }
    .eyebrow {
      margin: 0;
      color: var(--accent);
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      font-size: 0.8rem;
    }
    h1 {
      margin: 0.5rem 0 0.75rem;
      font-size: clamp(1.7rem, 3.4vw, 2.4rem);
      line-height: 1.15;
      letter-spacing: -0.02em;
    }
    .lead {
      margin: 0;
      max-width: 720px;
      font-size: 1.05rem;
      color: var(--text-2);
    }
    .steps {
      list-style: none;
      padding: 0;
      margin: 2rem 0;
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
      gap: 0.9rem;
      counter-reset: none;
    }
    .steps li,
    .card {
      padding: 1.1rem 1.2rem;
      border-radius: var(--radius);
      background: var(--surface);
      border: 1px solid var(--border);
      box-shadow: var(--shadow);
    }
    .n {
      display: inline-grid;
      place-items: center;
      width: 30px;
      height: 30px;
      border-radius: 50%;
      background: var(--accent-soft);
      color: var(--accent);
      font-weight: 700;
    }
    h2 {
      margin: 0.6rem 0 0.35rem;
      font-size: 1.05rem;
    }
    .steps p,
    .card p {
      margin: 0;
      color: var(--text-2);
    }
    .steps .tech {
      margin-top: 0.6rem;
      font-family: var(--mono);
      font-size: 0.8rem;
      color: var(--text);
    }
    .two {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
      gap: 0.9rem;
    }
    .card h2 {
      margin-top: 0;
    }
    .cta {
      display: flex;
      gap: 0.75rem;
      flex-wrap: wrap;
      margin-top: 2rem;
    }
    .btn {
      padding: 0.6rem 1.1rem;
      border-radius: 999px;
      background: var(--accent);
      color: var(--surface);
      font-weight: 600;
      text-decoration: none;
      border: 1px solid transparent;
    }
    .btn.ghost {
      background: var(--surface);
      color: var(--text);
      border-color: var(--border);
    }
  `,
})
export class About {
  readonly steps = [
    {
      title: 'Generate',
      text: 'Seeded accounts make everyday payments, with fraud scenarios and harmless look-alikes mixed in.',
      tech: 'Python, NumPy',
    },
    {
      title: 'Stream',
      text: 'Every payment goes onto a stream that the scorer reads as a consumer group.',
      tech: 'Redis Streams',
    },
    {
      title: 'Score',
      text: '21 features per event, eight rules and an Isolation Forest decide whether to flag it.',
      tech: 'scikit-learn, FastAPI',
    },
    {
      title: 'Watch',
      text: 'Scored events reach this page over a WebSocket, rendered first on the server.',
      tech: 'Angular SSR, WebSocket',
    },
  ];
}
