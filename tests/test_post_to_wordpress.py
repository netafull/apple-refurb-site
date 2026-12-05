"""post_to_wordpress の下書き重複防止・再試行・ファミリー抽出のテスト。

XML-RPC(create_draft)とntfy(notify_ntfy)はスタブに差し替え、外部には出ない。
実行: python3 -m unittest discover -s tests -v
"""

import contextlib
import datetime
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

import post_to_wordpress as p  # noqa: E402

TODAY = datetime.date(2026, 12, 5)
TOMORROW = datetime.date(2026, 12, 6)
NBSP = " "


def make_config():
    cat = {
        "label": "Mac",
        "image_url": "https://example.invalid/i.png",
        "image_width": 1,
        "image_height": 1,
        "apple_link": "https://example.invalid/a",
        "amazon_link": "https://example.invalid/z",
        "tag_id": 7,
    }
    return {
        "site_url": "https://apple.example.invalid/",
        "wordpress": {
            "site_url": "https://wp.example.invalid",
            "username": "u",
            "category_id": 1,
            "rakuten_link": "https://example.invalid/r",
            "categories": {"mac": dict(cat), "ipad": dict(cat, label="iPad")},
        },
    }


ITEMS = {
    "items": [
        {"category": "mac", "title": "MacBook Air 13インチ", "price": 100000},
        {"category": "ipad", "title": "iPad mini 6", "price": 50000},
    ]
}


class RunMixin(unittest.TestCase):
    """一時ディレクトリに設定・在庫・入荷を置き、main()を外部アクセス無しで走らせる。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.paths = {
            "CONFIG_PATH": d / "config.json",
            "ITEMS_PATH": d / "items.json",
            "NEW_ARRIVALS_PATH": d / "new_arrivals.json",
            "DRAFTS_PATH": d / "wp_drafts.json",
        }
        self.paths["CONFIG_PATH"].write_text(json.dumps(make_config()), encoding="utf-8")
        self.paths["ITEMS_PATH"].write_text(json.dumps(ITEMS), encoding="utf-8")
        self.set_arrivals(["mac"])
        self.today = TODAY
        self.create = mock.Mock(side_effect=lambda *a, **k: 100 + self.create.call_count)
        self.ntfy = mock.Mock()
        self.env = {
            "WORDPRESS_APP_PASSWORD": "SECRET-PW-XYZ",
            "NTFY_TOPIC": "SECRET-TOPIC-XYZ",
            "FORCE_CATEGORY": "",
        }

    def set_arrivals(self, cats):
        self.paths["NEW_ARRIVALS_PATH"].write_text(
            json.dumps([{"category": c} for c in cats]), encoding="utf-8"
        )

    def run_main(self):
        patches = [mock.patch.object(p, k, v) for k, v in self.paths.items()]
        patches += [
            mock.patch.object(p, "create_draft", self.create),
            mock.patch.object(p, "notify_ntfy", self.ntfy),
            mock.patch.object(p, "_today", lambda: self.today),
            mock.patch.dict(os.environ, self.env),
            mock.patch.object(sys, "argv", ["post_to_wordpress.py"]),
        ]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as st:
            for m in patches:
                st.enter_context(m)
            st.enter_context(contextlib.redirect_stdout(out))
            st.enter_context(contextlib.redirect_stderr(err))
            rc = p.main()
        self.assertEqual(rc, 0)
        return out.getvalue() + err.getvalue()

    def drafts(self):
        return json.loads(self.paths["DRAFTS_PATH"].read_text(encoding="utf-8"))


class TestDedup(RunMixin):
    def test_creates_once_and_records(self):
        self.run_main()
        self.assertEqual(self.create.call_count, 1)
        self.assertEqual(self.drafts()["2026-12-05"]["mac"], {"post_id": 101})
        self.assertEqual(self.ntfy.call_count, 1)

    def test_same_day_same_category_is_skipped(self):
        self.run_main()
        log = self.run_main()
        self.assertEqual(self.create.call_count, 1)
        self.assertEqual(self.ntfy.call_count, 1)  # 重複通知なし
        self.assertIn("作成済み", log)
        self.assertEqual(self.drafts()["2026-12-05"]["mac"], {"post_id": 101})  # 上書きしない

    def test_other_category_and_next_day_still_created(self):
        self.run_main()
        self.set_arrivals(["ipad"])
        self.run_main()
        self.assertEqual(self.create.call_count, 2)
        self.today = TOMORROW
        self.set_arrivals(["mac"])
        self.run_main()
        self.assertEqual(self.create.call_count, 3)

    def test_old_records_pruned(self):
        old = {f"2026-11-{d:02d}": {"mac": {"post_id": d}} for d in range(1, 30)}
        old["2026-12-04"] = {"mac": {"post_id": 1}}
        self.paths["DRAFTS_PATH"].write_text(json.dumps(old), encoding="utf-8")
        self.set_arrivals(["ipad"])
        self.run_main()
        self.assertEqual(sorted(self.drafts()), ["2026-12-04", "2026-12-05"][: p.DRAFT_RECORD_KEEP_DAYS])


class TestRetry(RunMixin):
    def fail_n(self, n):
        calls = {"n": 0}

        def f(*a, **k):
            calls["n"] += 1
            if calls["n"] <= n:
                raise OSError("boom")
            return 555

        self.create.side_effect = f

    def test_failure_recorded_and_notified_once(self):
        self.fail_n(99)
        self.run_main()
        rec = self.drafts()["2026-12-05"]["mac"]
        self.assertTrue(rec["failed"])
        self.assertEqual(rec["attempts"], 1)
        self.assertEqual(self.ntfy.call_count, 1)
        self.assertIn("失敗", self.ntfy.call_args[0][1])
        # 2回目の失敗では通知しない
        self.run_main()
        self.assertEqual(self.drafts()["2026-12-05"]["mac"]["attempts"], 2)
        self.assertEqual(self.ntfy.call_count, 1)

    def test_retry_next_run_without_new_arrivals(self):
        self.fail_n(1)
        self.run_main()
        self.set_arrivals([])
        self.run_main()
        self.assertEqual(self.create.call_count, 2)
        self.assertEqual(self.drafts()["2026-12-05"]["mac"], {"post_id": 555})
        # 失敗通知1通 + 成功通知1通
        self.assertEqual(self.ntfy.call_count, 2)
        # 成功後は再試行しない
        self.run_main()
        self.assertEqual(self.create.call_count, 2)

    def test_attempt_limit(self):
        self.fail_n(99)
        for _ in range(p.MAX_ATTEMPTS_PER_DAY + 3):
            self.run_main()
        self.assertEqual(self.create.call_count, p.MAX_ATTEMPTS_PER_DAY)
        self.assertEqual(self.ntfy.call_count, 1)

    def test_failed_yesterday_not_retried_today(self):
        self.paths["DRAFTS_PATH"].write_text(
            json.dumps({"2026-12-04": {"mac": {"failed": True, "attempts": 1}}}),
            encoding="utf-8",
        )
        self.set_arrivals([])
        self.run_main()
        self.assertEqual(self.create.call_count, 0)

    def test_secrets_not_in_logs_or_failure_notification(self):
        self.fail_n(99)
        log = self.run_main()
        self.assertNotIn("SECRET-PW-XYZ", log)
        self.assertNotIn("SECRET-TOPIC-XYZ", log)
        # 通知本文(title/message)にもエラー詳細や認証情報を載せない
        _topic, title, message = self.ntfy.call_args[0][:3]
        self.assertNotIn("SECRET-PW-XYZ", title + message)
        self.assertNotIn("boom", title + message)


class TestFamilies(unittest.TestCase):
    def test_iphone_nbsp_between_pro_and_max(self):
        t = f"iPhone 15 Pro{NBSP}Max 256GB"
        self.assertEqual(p.iphone_families([t]), ["iPhone 15 Pro Max"])

    def test_iphone_basic_and_e(self):
        got = p.iphone_families(["iPhone 16e 128GB", "iPhone 15 Plus", "iPhone 15"])
        self.assertEqual(got, ["iPhone 15", "iPhone 15 Plus", "iPhone 16e"])

    def test_watch_ipad_mac(self):
        self.assertEqual(
            p.watch_families(["Apple Watch Series 10", "Apple Watch Ultra 2"]),
            ["Apple Watch Series 10", "Ultra 2"],
        )
        self.assertEqual(
            p.ipad_families(["iPad mini 6", "11インチiPad Pro"]),
            ["iPad mini", "11インチiPad Pro"],
        )
        self.assertEqual(p.mac_families(["iMac 24", "MacBook Air 13"]), ["MacBook Air", "iMac"])


class TestEsc(unittest.TestCase):
    def test_esc(self):
        self.assertEqual(p.esc("A&B <i> >"), "A&amp;B &lt;i&gt; &gt;")
        self.assertEqual(p.esc("&lt;"), "&amp;lt;")


if __name__ == "__main__":
    unittest.main()
