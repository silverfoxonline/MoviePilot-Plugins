"""TL gift calendar tests with a synthetic account and no network."""
import datetime
import importlib.util
import sys
import types
import unittest
from unittest.mock import MagicMock, Mock, patch

from test_v3_event_failure_retry import ROOT, STUBS


def page(text):
    return Mock(status_code=200, text=text)


CALENDAR = """
<script>var giftUserID = 42;</script>
<div id="2026-12-29" class="giftDay"><span>Sorry, you missed the gift of this day...</span></div>
<div id="2026-12-30" class="giftDay disabled"><span>388 TL Points</span></div>
<div id="2026-12-31" class="btn giftDay activeBtn"><i class="gift-icon"></i></div>
<div id="2027-01-01" class="btn disabled giftDay"><i class="gift-icon"></i></div>
"""


class TLTest(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("tl", ROOT / "plugins.v3/tleventclaim/__init__.py")
        self.tl = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, STUBS):
            spec.loader.exec_module(self.tl)
        self.tl.settings = types.SimpleNamespace(PROXY={"https": "http://proxy.invalid"}, TZ="UTC", USER_AGENT="test")
        self.tl.SiteOper = Mock()
        self.tl.SiteOper.return_value.get_by_domain.return_value = None
        self.tl.requests = MagicMock()
        self.session = self.tl.requests.Session.return_value.__enter__.return_value
        self.session.get.return_value = page(CALENDAR)
        self.plugin = self.tl.TLEventClaim()
        self.data = {}
        self.plugin.get_data = self.data.get
        self.plugin.save_data = self.data.__setitem__
        self.plugin.post_message = Mock()
        self.plugin.init_plugin({"cookie": "test", "use_proxy": True})
        self.today = datetime.date(2026, 12, 31)

    def test_claim_and_ui(self):
        self.session.post.return_value.status_code = 200
        self.session.post.return_value.json.return_value = {"perk": "100 TL Points"}
        result = self.plugin._do_claim(self.today)
        self.assertEqual(result["status"], "成功")
        self.session.proxies.update.assert_called_once_with(self.tl.settings.PROXY)
        self.assertEqual(self.session.post.call_args.kwargs["data"], {"date": "2026-12-31", "userID": "42"})
        with patch.object(self.plugin, "_do_claim", return_value=result), patch.object(
                self.plugin, "_notification_activity_status", return_value="进行中"):
            self.plugin._claim_reward()
        self.assertIn("已领取 2/过期 1/待开放 1", self.plugin.post_message.call_args.kwargs["text"])
        self.assertIn("488", str(self.plugin.get_page()))
        self.assertIn("2027-01-01", str(self.plugin.get_page()))
        self.assertFalse(self.plugin.get_form()[1]["use_proxy"])
        self.assertEqual(self.plugin._do_claim(datetime.date(2027, 1, 2))["status"], "已结束")
        self.session.get.assert_called_once_with(self.plugin.DEFAULT_GIFT_URL, timeout=30, allow_redirects=False)
        self.assertEqual(self.plugin.get_form()[1]["gift_url"], self.plugin.DEFAULT_GIFT_URL)

    def test_claimed(self):
        self.assertEqual(self.plugin._do_claim(datetime.date(2026, 12, 30))["reward"], "388 TL Points")
        self.session.post.assert_not_called()

    def test_custom_url(self):
        url = "https://www.torrentleech.org/profile/test/gifts"
        self.plugin.init_plugin({"cookie": "test", "gift_url": url})
        self.plugin.update_config = Mock()
        self.plugin._save_config()
        self.assertEqual(self.plugin.update_config.call_args.args[0]["gift_url"], url)
        self.plugin._do_claim(datetime.date(2026, 12, 30))
        self.session.get.assert_called_once_with(url, timeout=30, allow_redirects=False)

    def test_invalid_url(self):
        self.plugin.init_plugin({"cookie": "test", "gift_url": "https://www.torrentleech.org.evil.invalid/profile/test/gifts"})
        self.assertEqual(self.plugin._do_claim(self.today)["status"], "失败")
        self.session.get.assert_not_called()
        self.session.post.assert_not_called()

    def test_login(self):
        self.session.get.return_value = page("login")
        self.assertEqual(self.plugin._do_claim(self.today)["status"], "失败")
        self.session.post.assert_not_called()

    def test_no_proxy(self):
        self.tl.settings.PROXY = None
        self.assertEqual(self.plugin._do_claim(self.today)["status"], "失败")
        self.tl.requests.Session.assert_not_called()

    def test_error_is_not_a_reward(self):
        self.session.post.return_value.status_code = 200
        self.session.post.return_value.json.return_value = {"error": "denied"}
        self.assertEqual(self.plugin._do_claim(self.today)["status"], "失败")

    def test_disabled(self):
        self.assertEqual(self.plugin._do_claim(datetime.date(2027, 1, 1))["status"], "待开放")
        self.session.post.assert_not_called()

    def test_retry_follows_gmt_midnight(self):
        self.plugin._scheduler = Mock()
        shanghai = datetime.timezone(datetime.timedelta(hours=8))
        for hour, expected in [(15, 1), (19, 0)]:
            instant = datetime.datetime(2026, 12, 31, hour, tzinfo=datetime.timezone.utc)
            self.plugin._scheduler.reset_mock()
            with patch.object(self.tl, "datetime", wraps=datetime) as clock, \
                    patch.object(self.tl, "pytz", timezone=lambda _: shanghai), \
                    patch.object(self.plugin, "_do_claim", return_value={"status": "待开放", "message": "等待"}):
                clock.timezone = datetime.timezone
                clock.timedelta = datetime.timedelta
                clock.datetime.now.side_effect = lambda tz=None: instant.astimezone(tz)
                self.plugin._claim_reward()
            self.assertEqual(self.plugin._scheduler.add_job.call_count, expected)

    def test_finished_stops_schedule(self):
        self.plugin._enabled = True
        result = {"status": "已结束", "days": self.plugin._calendar(CALENDAR)}
        with patch.object(self.plugin, "_do_claim", return_value=result) as claim, \
                patch.object(self.plugin, "_remove_finished_schedule") as remove:
            self.plugin._claim_reward()
            self.plugin._claim_reward()
            claim.assert_called_once()
            remove.assert_called_once()
        self.assertEqual(self.plugin.get_service(), [])
        self.assertIn("每日自动领取已停止", self.plugin.post_message.call_args.kwargs["text"])
