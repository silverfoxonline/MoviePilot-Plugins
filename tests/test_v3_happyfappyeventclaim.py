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


if __name__ == "__main__":
    unittest.main()
