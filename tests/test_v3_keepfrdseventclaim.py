"""KeepFrds tests use synthetic calendar data and do not contact the site."""
import datetime
import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from test_v3_orpheuseventclaim import stubs

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location("keepfrdseventclaim", ROOT / "plugins.v3/keepfrdseventclaim/__init__.py")
module = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, stubs):
    spec.loader.exec_module(module)
Plugin = module.KeepFrdsEventClaim


def page(today, opened=False, action="open", csrf="fixture"):
    date = today.isoformat()
    if opened:
        card = f'''<form class="christmas-door christmas-door-today" method="get" action="/christmas.php#christmas-note"><input name="day" value="{today.day}"><button><time datetime="{date}">{today.day}</time><span>已打开 · +9,170 魔力</span></button></form>'''
    else:
        card = f'''<form class="christmas-door christmas-door-today" method="post" action="/christmas.php"><input type="hidden" name="day" value="{today.day}"><input type="hidden" name="csrf_token" value="{csrf}"><input type="hidden" name="season_year" value="{today.year}"><button type="submit" name="action" value="{action}"><time datetime="{date}">{today.day}</time><span>今日可打开</span></button></form>'''
    return f'''<html><body><section id="christmas-calendar"><h2 id="christmas-calendar-title">十二月礼盒</h2><ol class="christmas-doors"><li>{card}</li></ol></section></body></html>'''


class KeepFrdsTest(unittest.TestCase):
    def setUp(self):
        self.today = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).date()

    def test_parse_open_and_claimed(self):
        before = module.parse_calendar(page(self.today), self.today)
        self.assertEqual(before["days"][0]["status"], "今日待领取")
        self.assertIn(("action", "open"), before["claim"]["fields"])
        after = module.parse_calendar(page(self.today, opened=True), self.today)
        self.assertEqual(after["days"][0]["status"], "已领取")
        self.assertEqual(after["days"][0]["rewards"], ["9,170 魔力"])
        self.assertIsNone(after["claim"])

    def test_reject_like_empty_token_foreign_url_and_wrong_date(self):
        for html in (page(self.today, action="like"), page(self.today, csrf=""),
                     page(self.today).replace('action="/christmas.php"', 'action="https://bad.example/christmas.php"')):
            with self.assertRaises(ValueError):
                module.parse_calendar(html, self.today)
        with self.assertRaises(ValueError):
            module.parse_calendar(page(self.today), self.today + datetime.timedelta(days=1))

    def test_already_claimed_does_not_post(self):
        session = MagicMock()
        plugin = Plugin(); plugin._cookie = "fixture=value"
        with patch.object(module.requests, "Session", return_value=session), patch.object(module, "SiteOper") as site:
            site.return_value.get_by_domain.return_value = None
            with patch.object(plugin, "_get_page", return_value={"claim": None, "status": "已领取"}):
                result = plugin._run()
        self.assertEqual(result["status"], "已领取")
        session.__enter__.return_value.post.assert_not_called()

    def test_claim_posts_once_and_verifies_original_day(self):
        session = MagicMock(); client = session.__enter__.return_value
        client.post.return_value = types.SimpleNamespace(status_code=302)
        date = self.today.isoformat()
        before = {"claim": {"url": Plugin.URL, "fields": [("action", "open")], "date": date}, "status": "今日待领取"}
        after = {"claim": None, "days": [{"date": date, "status": "已领取", "rewards": ["9,170 魔力"]}]}
        plugin = Plugin(); plugin._cookie = "fixture=value"
        with patch.object(module.requests, "Session", return_value=session), patch.object(module, "SiteOper") as site:
            site.return_value.get_by_domain.return_value = None
            with patch.object(plugin, "_get_page", side_effect=[before, after]) as get_page:
                result = plugin._run()
        self.assertEqual(result["status"], "成功")
        self.assertEqual(result["reward"], "9,170 魔力")
        client.post.assert_called_once()
        self.assertFalse(client.post.call_args.kwargs["allow_redirects"])
        self.assertEqual(get_page.call_args.kwargs["day"], self.today.day)

    def test_manifest_and_reward(self):
        data = json.loads((ROOT / "package.v3.json").read_text(encoding="utf-8"))
        self.assertEqual(data["KeepFrdsEventClaim"]["version"], Plugin.plugin_version)
        self.assertEqual(Plugin._reward_info("9,170 魔力")["display"], "魔力 9,170")
        self.assertEqual(Plugin._reward_info("未知礼物")["display"], "未知礼物")

    def test_unverified_response_is_failure_and_never_replayed(self):
        session = MagicMock(); client = session.__enter__.return_value
        client.post.return_value = types.SimpleNamespace(status_code=200)
        date = self.today.isoformat()
        before = {"claim": {"url": Plugin.URL, "fields": [("action", "open")], "date": date}, "status": "今日待领取"}
        after = {"claim": None, "days": [{"date": date, "status": "状态未知", "rewards": []}]}
        plugin = Plugin(); plugin._cookie = "fixture=value"
        with patch.object(module.requests, "Session", return_value=session), patch.object(module, "SiteOper") as site:
            site.return_value.get_by_domain.return_value = None
            with patch.object(plugin, "_get_page", side_effect=[before, after]):
                with self.assertRaisesRegex(ValueError, "未能核验"):
                    plugin._run()
        client.post.assert_called_once()

    def test_page_shows_calendar_and_magic_totals(self):
        plugin = Plugin()
        snapshot = {"title": "十二月礼盒", "days": [{"date": "2026-12-01", "status": "已过期未领"},
                    {"date": "2026-12-02", "status": "已领取"}, {"date": "2026-12-03", "status": "待开放"}],
                    "history": [{"date": "2026-12-02", "reward": "9,170 魔力"}], "prompt": "fixture prompt"}
        plugin.get_data = lambda key: {"snapshot": snapshot, "logs": []}.get(key)
        text = str(plugin.get_page())
        for expected in ("活动总天数", "已过期未领", "待开放", "魔力", "9,170", "fixture prompt"):
            self.assertIn(expected, text)


if __name__ == "__main__":
    unittest.main()
