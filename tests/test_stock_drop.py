"""取得成功後の在庫激減ガード(fetch_refurb.find_stock_drops / main)のテスト。HTTPは使わない。

実行: python3 -m unittest discover -s tests -v
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_refurb  # noqa: E402

CATS = [{"slug": "mac", "name": "Mac"}, {"slug": "homepod", "name": "HomePod"}]


def state_of(slug, n, sold=0):
    return {
        f"{slug}{i}": {"category": slug, "sold_out_at": "2026-12-01" if i < sold else None}
        for i in range(n)
    }


def tile(i):
    return {
        "partNumber": f"P{i}", "title": f"Mac {i}",
        "price": {"currentPrice": {"raw_amount": "98800"}},
    }


class FindStockDropsTest(unittest.TestCase):
    def drops(self, state, counts, ok=("mac", "homepod")):
        return fetch_refurb.find_stock_drops(CATS, state, counts, set(ok))

    def test_empty_tiles_is_flagged(self):
        self.assertEqual(self.drops(state_of("mac", 20), {"mac": 0}), [("Mac", 20, 0)])

    def test_exactly_half_passes(self):
        self.assertEqual(self.drops(state_of("mac", 20), {"mac": 10}), [])

    def test_just_under_half_is_flagged(self):
        self.assertEqual(self.drops(state_of("mac", 20), {"mac": 9}), [("Mac", 20, 9)])

    def test_normal_decrease_passes(self):
        self.assertEqual(self.drops(state_of("mac", 20), {"mac": 15}), [])

    def test_small_prev_is_ignored(self):
        self.assertEqual(self.drops(state_of("homepod", 3), {"homepod": 0}), [])

    def test_threshold_boundary_prev_is_checked(self):
        self.assertEqual(self.drops(state_of("homepod", 4), {"homepod": 1}), [("HomePod", 4, 1)])

    def test_sold_out_entries_not_counted_as_prev(self):
        self.assertEqual(self.drops(state_of("mac", 20, sold=17), {"mac": 0}), [])

    def test_failed_fetch_slug_is_not_judged_here(self):
        self.assertEqual(self.drops(state_of("mac", 20), {}, ok=("homepod",)), [])


class MainGuardTest(unittest.TestCase):
    def run_main(self, tiles_by_slug, state, env=None):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "config.json").write_text(
                json.dumps({"categories": CATS, "base_url": "https://x"}), encoding="utf-8"
            )
            (d / "state.json").write_text(json.dumps(state), encoding="utf-8")
            paths = {
                "CONFIG_PATH": d / "config.json",
                "STATE_PATH": d / "state.json",
                "ITEMS_PATH": d / "items.json",
                "HISTORY_PATH": d / "history.json",
                "NEW_ARRIVALS_PATH": d / "new.json",
            }
            before = (d / "state.json").read_text(encoding="utf-8")
            err = io.StringIO()
            envs = {k: v for k, v in os.environ.items() if k != "ALLOW_STOCK_DROP"}
            envs.update(env or {})
            with contextlib.ExitStack() as st:
                for k, v in paths.items():
                    st.enter_context(mock.patch.object(fetch_refurb, k, v))
                st.enter_context(mock.patch.object(fetch_refurb, "REQUEST_INTERVAL", 0))
                st.enter_context(mock.patch.dict(os.environ, envs, clear=True))
                st.enter_context(
                    mock.patch.object(fetch_refurb, "fetch_html_with_retry", lambda s, b: s)
                )
                st.enter_context(
                    mock.patch.object(
                        fetch_refurb, "extract_bootstrap",
                        lambda slug: {"tiles": tiles_by_slug[slug]},
                    )
                )
                st.enter_context(contextlib.redirect_stderr(err))
                st.enter_context(contextlib.redirect_stdout(io.StringIO()))
                rc = fetch_refurb.main()
            after = (d / "state.json").read_text(encoding="utf-8")
            return rc, err.getvalue(), before == after

    def test_empty_tiles_aborts_and_keeps_state(self):
        state = {**state_of("mac", 20), **state_of("homepod", 1)}
        rc, err, unchanged = self.run_main(
            {"mac": [], "homepod": [tile(100)]}, state
        )
        self.assertEqual(rc, 1)
        self.assertIn("前回在庫20件→今回0件", err)
        self.assertTrue(unchanged)

    def test_allow_stock_drop_bypasses(self):
        state = {**state_of("mac", 20), **state_of("homepod", 1)}
        rc, _, unchanged = self.run_main(
            {"mac": [], "homepod": [tile(100)]}, state, env={"ALLOW_STOCK_DROP": "1"}
        )
        self.assertEqual(rc, 0)
        self.assertFalse(unchanged)

    def test_normal_decrease_passes(self):
        state = {**state_of("mac", 20), **state_of("homepod", 1)}
        rc, _, _ = self.run_main(
            {"mac": [tile(i) for i in range(15)], "homepod": [tile(100)]}, state
        )
        self.assertEqual(rc, 0)

    def test_small_category_sold_out_passes(self):
        state = {**state_of("mac", 20), **state_of("homepod", 1)}
        rc, _, _ = self.run_main(
            {"mac": [tile(i) for i in range(20)], "homepod": []}, state
        )
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
