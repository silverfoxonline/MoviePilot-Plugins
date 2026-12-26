"""OPS claim parsing and request safety with synthetic data only."""
import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from test_seedpooleventclaim import STUBS, module

ROOT = Path(__file__).parents[1]
PATH = ROOT / "plugins.v3/orpheuseventclaim/__init__.py"
stubs = dict(STUBS)
stubs.update({
    "app.db.oper": module("app.db.oper"),
    "app.db.oper.site": module("app.db.oper.site", SiteOper=Mock()),
    "app.sdk": module("app.sdk"),
    "app.sdk.config": module("app.sdk.config", settings=types.SimpleNamespace(TZ="UTC", USER_AGENT="test", PROXY={})),
    "app.sdk.logging": module("app.sdk.logging", logger=Mock()),
    "app.sdk.plugin": module("app.sdk.plugin", _PluginBase=object),
    "app.schemas.types": module("app.schemas.types", MessageType=types.SimpleNamespace(SiteMessage="site")),
})
spec = importlib.util.spec_from_file_location("orpheuseventclaim", PATH)
mod = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, stubs):
    spec.loader.exec_module(mod)
Plugin = mod.OrpheusEventClaim

READY = '''<html><body data-auth="fixture-auth" data-id="42"><div id="content"><h1>2026 Advent Calendar</h1>
<img id="gift-box" data-d="2026-12-01" data-i="3" data-s="fixture-signature" />
<h4>No gifts received so far.</h4></div><div id="footer">Date: 2026-12-01 01:45</div></body></html>'''
CLAIMED = '''<html><body><div id="content"><h1>2026 Advent Calendar</h1>
<h4>Come back in 22 hours!</h4><table id="gift-event-detail"><tr><td>Date</td><td>Name</td></tr>
<tr><td>2026-12-01 01:52</td><td>Add 250 MiB to your upload stats</td></tr></table>
</div><div id="footer">Date: 2026-12-01 01:52</div></body></html>'''


class OpsTest(unittest.TestCase):
    def test_finished_requires_logged_in_event_page(self):
        page = '<div id="content"><h1>The event has finished</h1></div>'
        with self.assertRaises(ValueError):
            Plugin._parse(page)
        result = Plugin._parse('<a href="logout.php">Logout</a>' + page)
        self.assertEqual(result["status"], "已结束")
        self.assertIsNone(result["claim"])

    def test_parse_real_structure(self):
        ready = Plugin._parse(READY)
        self.assertEqual(ready["status"], "今日待领取")
        self.assertEqual(set(ready["claim"]), {"d", "i", "s", "auth", "u"})
        claimed = Plugin._parse(CLAIMED)
        self.assertEqual(claimed["status"], "已领取")
        self.assertEqual(claimed["history"][0]["reward"], "Add 250 MiB to your upload stats")
        self.assertIsNone(claimed["claim"])

    def test_reject_cross_date_missing_fields_and_conflict(self):
        for page in (READY.replace('data-d="2026-12-01"', 'data-d="2026-11-30"'),
                     READY.replace('data-s="fixture-signature"', ''),
                     READY.replace('</div><div id="footer">', '<table id="gift-event-detail"><tr><td>2026-12-01 01:52</td><td>reward</td></tr></table></div><div id="footer">')):
            with self.assertRaises(ValueError):
                Plugin._parse(page)

    def test_claimed_never_posts(self):
        session = Mock()
        session.get.return_value = types.SimpleNamespace(status_code=200, text=CLAIMED)
        manager = Mock()
        manager.__enter__ = Mock(return_value=session)
        manager.__exit__ = Mock(return_value=False)
        plugin = Plugin()
        plugin._cookie = "test=value"
        with patch.object(mod.requests, "Session", return_value=manager), patch.object(mod, "SiteOper") as site:
            site.return_value.get_by_domain.return_value = None
            result = plugin._run()
        self.assertEqual(result["status"], "已领取")
        session.post.assert_not_called()

    def test_claim_posts_once_and_verifies_same_day(self):
        session = Mock()
        session.get.side_effect = [types.SimpleNamespace(status_code=200, text=READY), types.SimpleNamespace(status_code=200, text=CLAIMED)]
        session.post.return_value = types.SimpleNamespace(status_code=200, json=lambda: {"status": "success"})
        manager = Mock()
        manager.__enter__ = Mock(return_value=session)
        manager.__exit__ = Mock(return_value=False)
        plugin = Plugin()
        plugin._cookie = "test=value"
        with patch.object(mod.requests, "Session", return_value=manager), patch.object(mod, "SiteOper") as site:
            site.return_value.get_by_domain.return_value = None
            result = plugin._run()
        self.assertEqual(result["status"], "成功")
        session.post.assert_called_once()
        self.assertEqual(session.post.call_args.args[0], Plugin.URL + "?action=open")
        self.assertFalse(session.post.call_args.kwargs["allow_redirects"])

    def test_manifest_version(self):
        data = json.loads((ROOT / "package.v3.json").read_text(encoding="utf-8"))
        self.assertEqual(data["OrpheusEventClaim"]["version"], Plugin.plugin_version)

    def test_notification_reports_known_counts_and_failure(self):
        record = {"status": "失败", "message": "验证失败"}
        text = Plugin._notification_text(record, {"title": "Advent", "history": [{"date": "2026-12-01"}]})
        self.assertIn("📊 已领1 / 过期— / 待开—", text)
        self.assertIn("⚠️ 失败原因：验证失败", text)
        self.assertEqual(text.splitlines().count("━━━━━━━━━━"), 2)
        self.assertIn("暂无数据", Plugin._notification_text(record, {}))

    def test_notification_activity_status_reflects_recognized_page(self):
        for status in ("今日待领取", "已领取", "等待开放", "成功"):
            with self.subTest(status=status):
                text = Plugin._notification_text({"status": status}, {"status": status, "history": []})
                self.assertIn("🟢 状态：进行中", text)
        for snapshot in ({}, {"status": "失败"}, {"status": "成功"}, {"history": [], "status": "未知"}):
            with self.subTest(snapshot=snapshot):
                self.assertIn("❔ 状态：未知", Plugin._notification_text({"status": "失败"}, snapshot))

    def test_page_displays_known_rewards_without_inventing_calendar(self):
        plugin = Plugin()
        snapshot = {"history": [{"date": "2026-12-01 01:52", "reward": "Add 250 MiB to your upload stats"}]}
        plugin.get_data = lambda key: {"snapshot": snapshot, "logs": []}.get(key)
        page = str(plugin.get_page())
        self.assertIn("活动总天数", page)
        self.assertIn("完整活动天数未知", page)
        self.assertIn("250 MiB", page)
        self.assertIn("本活动执行历史", page)

    def test_reward_types_and_unknown_fallback(self):
        samples = (("Add 250 MiB to your upload stats", "上传量 250 MiB"),
                   ("Remove 10 GiB from your download stats", "减少下载量 10 GiB"),
                   ("2 Freeleech Tokens", "Freeleech Token 2 个"),
                   ("A mysterious gift", "A mysterious gift"))
        for raw, expected in samples:
            with self.subTest(raw=raw):
                self.assertEqual(Plugin._reward_info(raw)["display"], expected)
        self.assertEqual(Plugin._reward_info("Add 10 GiB to your download stats")["kind"], "unknown")
        self.assertIn("减少下载量 10 GiB", Plugin._notification_text({"status": "成功", "reward": samples[1][0]}, {}))
        table = Plugin._table(("日期", "状态"), [("2026-12-02", ("✅ 上传量 250 MiB", "已领取"))])
        self.assertIn("'title': '已领取'", str(table))
        self.assertNotIn("✅ 已领取", str(table))

    def test_reward_totals_keep_upload_and_download_separate(self):
        plugin = Plugin()
        history = [{"date": "2026-12-01", "reward": "Add 250 MiB to your upload stats"},
                   {"date": "2026-12-02", "reward": "Remove 10 GiB from your download stats"},
                   {"date": "2026-12-03", "reward": "2 Freeleech Tokens"}]
        plugin.get_data = lambda key: {"snapshot": {"history": history}, "logs": []}.get(key)
        page = str(plugin.get_page())
        for expected in ("上传量", "250 MiB", "减少下载量", "10 GiB", "Freeleech Token", "2 个"):
            self.assertIn(expected, page)

    def test_unverified_post_is_failure_and_never_replayed(self):
        session = Mock()
        session.get.side_effect = [types.SimpleNamespace(status_code=200, text=READY), types.SimpleNamespace(status_code=200, text=READY)]
        session.post.return_value = types.SimpleNamespace(status_code=200, json=lambda: {"status": "success"})
        manager = Mock()
        manager.__enter__ = Mock(return_value=session)
        manager.__exit__ = Mock(return_value=False)
        plugin = Plugin()
        plugin._cookie = "test=value"
        with patch.object(mod.requests, "Session", return_value=manager), patch.object(mod, "SiteOper") as site:
            site.return_value.get_by_domain.return_value = None
            with self.assertRaisesRegex(ValueError, "未能核验"):
                plugin._run()
        session.post.assert_called_once()

    def test_redirect_is_not_followed(self):
        session = Mock()
        session.get.return_value = types.SimpleNamespace(status_code=302)
        with self.assertRaises(ValueError):
            Plugin._get_page(session)
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])


if __name__ == "__main__":
    unittest.main()
