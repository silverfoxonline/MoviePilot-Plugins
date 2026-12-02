"""Tests use synthetic calendar and form; no real authentication data."""
import datetime
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from test_v3_orpheuseventclaim import stubs

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location("happyfappyeventclaim", ROOT / "plugins.v3/happyfappyeventclaim/__init__.py")
module = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, stubs):
    spec.loader.exec_module(module)
Plugin = module.HappyFappyEventClaim


def page(state="Opened", form=""):
    today = datetime.datetime.now(datetime.timezone.utc).date()
    day = today.strftime("%d %b").lstrip("0")
    date = today.strftime("%d %b %Y").lstrip("0")
    cls = "is-open" if state == "Opened" else "is-today"
    return f'''<html><body><section id="gift-event-calendar"><header>{date} – {date}<h2 id="gift-event-title">Test event</h2></header>
    <div class="gift-event-day {cls}"><span>{day}</span><span>{state}</span></div>
    <section id="gift-open" class="gift-event-gift {cls}">{form}<p data-event-reward>100 credits</p></section></section></body></html>'''


class HappyFappyTest(unittest.TestCase):
    def test_claimed_page(self):
        result = Plugin._parse(page())
        self.assertEqual(result["status"], "已领取")
        self.assertIsNone(result["claim"])

    def test_marked_synthetic_form_and_foreign_rejection(self):
        form = '<form data-event-claim method="post" action="/events.php?id=5"><input type="hidden" name="token" value="fixture"></form>'
        self.assertIsNotNone(Plugin._parse(page("Ready", form))["claim"])
        with self.assertRaises(ValueError):
            Plugin._parse(page("Ready", form.replace('/events.php?id=5', 'https://other.example/events.php')))
        with self.assertRaises(ValueError):
            Plugin._parse(page("Ready", form.replace('value="fixture"', 'value=""')))

    def test_unmarked_form_is_not_submitted(self):
        with self.assertRaises(ValueError):
            Plugin._parse(page("Ready", '<form method="post" action="/events.php"></form>'))

    def test_manifest(self):
        data = json.loads((ROOT / "package.v3.json").read_text(encoding="utf-8"))
        self.assertEqual(data["HappyFappyEventClaim"]["version"], Plugin.plugin_version)

    def test_simplified_reward_and_status_tooltip(self):
        self.assertEqual(Plugin._reward_display("You got a piece of coal! Coal collected: 6"), "You got a piece of coal! Coal collected: 6")
        self.assertEqual(Plugin._reward_display("15,000 credits"), "Credits 15,000")
        self.assertEqual(Plugin._reward_display("2 Freeleech tokens"), "FL Token 2")
        self.assertEqual(Plugin._reward_display("10 GiB upload credit"), "上传量 10 GiB")
        self.assertEqual(Plugin._reward_display("unknown reward"), "unknown reward")
        table = Plugin._table(("日期", "状态"), [("2026-12-02", ("✅ 煤炭 × 1", "已领取"))])
        self.assertIn("'title': '已领取'", str(table))
        self.assertNotIn("✅ 已领取", str(table))

    def test_calendar_counts_in_page_and_notification(self):
        days = [{"date": "2026-12-01", "status": "已领取"}] + [
            {"date": f"2026-12-{i:02}", "status": "待开放"} for i in range(2, 25)]
        snapshot = {"title": "Test", "days": days, "history": [{"date": "2026-12-01", "reward": "100 credits"}]}
        plugin = Plugin()
        plugin.get_data = lambda key: {"snapshot": snapshot, "logs": []}.get(key)
        text = str(plugin.get_page())
        self.assertIn("活动总天数", text)
        self.assertIn("'text': '24'", text)
        self.assertIn("'text': '23'", text)
        notification = plugin._notification_text({"status": "已领取"}, snapshot)
        self.assertIn("总天数 24 / 已领取 1 / 待开放 23 / 未知 0", notification)

    def test_notification_activity_status_uses_site_date(self):
        snapshot = {"start": "2026-12-01", "end": "2026-12-24", "days": [{"status": "已领取"}]}
        for date, expected in (("2026-11-30", "⏳ 状态：尚未开始"), ("2026-12-02", "🟢 状态：进行中"), ("2026-12-25", "⛔ 状态：已截止"), ("", "❔ 状态：未知")):
            with self.subTest(date=date):
                self.assertIn(expected, Plugin._notification_text({"status": "成功"}, {**snapshot, "site_date": date}))


if __name__ == "__main__":
    unittest.main()
