"""Running the scorer as a process: poll until told to stop, then release the lease."""

import logging
import threading

from fraudsvc.scorer.consumer import Scorer

log = logging.getLogger(__name__)


def run_scorer(scorer: Scorer, stop: threading.Event) -> int:
    """Start the scorer (takes the lease), poll until `stop` is set, release the lease.

    Returns how many messages it processed. LeaseHeldError from start() and LeaseLostError from
    a poll propagate: the caller exits non-zero, by design (ADR-014 Amendment 2).
    """
    scorer.start()
    processed = 0
    try:
        while not stop.is_set():
            processed += scorer.poll_once()
    finally:
        scorer.stop()
    log.info("scorer stopped after %d messages", processed)
    return processed
