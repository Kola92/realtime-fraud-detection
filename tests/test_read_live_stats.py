"""scripts/read_live_stats.py finds the stats the server render put in the page (step 8d).

Unmarked: runs on the laptop too. No network: the page is a string.
"""

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "read_live_stats.py"
spec = importlib.util.spec_from_file_location("read_live_stats", SCRIPT)
read_live_stats = importlib.util.module_from_spec(spec)
spec.loader.exec_module(read_live_stats)

# The shape a production build renders (seen in the SSR server's output, 27 Dec 2026): the
# transfer-state key is a hash, the body sits under "b", and "/" is written as \u002F.
PAGE = (
    '<html><body><script id="ng-state" type="application/json">'
    '{"fraudsvc.apiUrl":"https:\\u002F\\u002Fapi.example",'
    '"faef68":{"b":{"window_events":500,"flagged":21,"pass":1,'
    '"first_occurred_at":"2026-01-22T23:00:00Z","last_occurred_at":"2026-01-23T08:47:06Z"},'
    '"h":{},"s":200,"st":"OK","u":"https:\\u002F\\u002Fapi.example\\u002Fapi\\u002Fv1\\u002Fstats",'
    '"rt":"json"},"__nghData__":[]}</script></body></html>'
)


def test_it_finds_the_rendered_stats():
    stats = read_live_stats.page_stats(PAGE)
    assert stats["flagged"] == 21
    assert stats["last_occurred_at"] == "2026-01-23T08:47:06Z"


def test_a_page_without_stats_gives_none():
    assert read_live_stats.page_stats("<html></html>") is None
    model_only = PAGE.replace("api\\u002Fv1\\u002Fstats", "api\\u002Fv1\\u002Fmodel")
    assert read_live_stats.page_stats(model_only) is None
    assert read_live_stats.describe(None) == "none in the page"
