// The API's shapes, as fraudsvc/api/schemas.py serves them (ADR-016). Times are ISO strings.

export type Channel = string;

export interface RuleHit {
  code: string;
  severity: string;
  detail: string;
}

export interface SlimEvent {
  txn_id: string;
  occurred_at: string;
  scored_at: string;
  account_id: string;
  amount_minor: number;
  currency: string;
  merchant_id: string;
  merchant_category: string;
  channel: Channel;
  geo: { country: string; city: string; lat: number; lon: number };
  rule_hits: RuleHit[];
  anomaly_score: number;
  flagged: boolean;
  flag_reasons: string[];
  score_latency_ms: number;
}

/** One event as the feed holds it: the stream entry's ID and the event. */
export interface FeedEvent {
  id: string;
  event: SlimEvent;
}

export interface ScoreBucket {
  low: number;
  high: number;
  count: number;
}

export interface Stats {
  window_events: number;
  flagged: number;
  flag_rate: number;
  by_reason: Record<string, number>;
  rule_hits: Record<string, number>;
  score_buckets: ScoreBucket[];
  first_occurred_at: string | null;
  last_occurred_at: string | null;
  invalid_scored: number;
  scored_gaps: number;
  demo_limit_reached: boolean;
  simulated_time: boolean;
  pass: number;
}

export interface MetricsRow {
  signal: string;
  alerts: number;
  alert_rate: number;
  precision: number;
  recall: number;
}

export interface ModelInfo {
  version: string;
  threshold: number;
  n_estimators: number;
  max_samples: number;
  seed: number;
  feature_schema_hash: string;
  train_start: string;
  validation_start: string;
  test_start: string;
  test_end: string;
  offline_metrics: {
    source: string;
    threshold: string;
    setup: string;
    test_events: number;
    test_fraud_events: number;
    prevalence: number;
    model_average_precision: number;
    rows: MetricsRow[];
    note: string;
  } | null;
  metrics_note: string;
}

export interface Alerts {
  count: number;
  events: SlimEvent[];
}

/** What the WebSocket sends (ADR-016 D7, ADR-015 D3). */
export type SocketMessage =
  | { type: 'snapshot'; pass: number; events: FeedEvent[] }
  | { type: 'event'; pass: number; id: string; event: SlimEvent }
  | { type: 'limit' };
