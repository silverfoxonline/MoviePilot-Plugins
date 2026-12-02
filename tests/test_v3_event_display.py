"""V3 multi-activity grouping and calendar display regression tests."""
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock
import types
from test_v3_orpheuseventclaim import stubs
from test_seedpooleventclaim import module

ROOT = Path(__file__).parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"plugins.v3/{name}/__init__.py")
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, stubs):
        spec.loader.exec_module(module)
    return module


class EventDisplayTest(unittest.TestCase):
    def test_historical_groups_and_missing_sp_activity(self):
        for folder, clsname, base in (("seedpooleventclaim", "SeedpoolEventClaim", "https://seedpool.org/events/"),
                                       ("aithereventclaim", "AitherEventClaim", "https://aither.cc/events/")):
            with self.subTest(folder=folder):
                cls = getattr(load(folder), clsname)
                plugin = cls()
                snapshots = {base + "1": {"event_title": "Current", "test_state": "进行中"},
                             base + "2": {"event_title": "Old", "test_state": "已过期", "status": "已结束"},
                             base + "3": {"event_title": "Missing", "test_state": "尚未开始"}}
                values = {"event_snapshots": snapshots, "claim_logs": [], "last_run": {},
                          "listed_events": {"urls": [base + "1"]}}
                plugin.get_data = values.get
                plugin._activity_status = lambda x: ("🟢", x["test_state"])
                plugin._event_page = lambda url, snapshot, records: [{"component": "div", "text": snapshot["event_title"]}]
                page = plugin.get_page()
                tabs = next(x for x in page if x.get("props", {}).get("class", "").endswith("event-tabs mt-4"))
                menus = [x for x in tabs["content"] if x.get("component") == "details"]
                labels = [x["content"][0]["text"] for x in menus]
                self.assertTrue(any(label.startswith("历史活动") for label in labels))
                old_menu = next(x for x in menus if x["content"][0]["text"].startswith("历史活动"))
                self.assertIn("Old", str(old_menu))
                self.assertNotIn("Current", str(old_menu))
                if folder == "seedpooleventclaim":
                    self.assertIn("Missing", str(old_menu))
                    self.assertIn("按已结束处理", str(old_menu))
                self.assertIn("Current", str(tabs))

    def test_sp_removed_list_entry_ends_and_reappearance_is_checked(self):
        module = load("seedpooleventclaim")
        plugin = module.SeedpoolEventClaim()
        plugin._cookie = "fixture=value"
        url = "https://seedpool.org/events/6"
        data = {"event_snapshots": {url: {"event_title": "Old", "days": [{"status": "待开放"}]}}, "ended_events": {}}
        plugin.get_data = data.get
        plugin.save_data = lambda key, value: data.update({key: value})
        plugin._request = lambda *a, **k: types.SimpleNamespace(url=plugin.EVENTS_URL, text="fixture")
        plugin._events = lambda _: []
        plugin._site_date = lambda _: "2026-12-02"
        plugin._claim_event = MagicMock(return_value={"event_url": url, "status": "成功"})
        session = MagicMock()
        with patch.object(module.requests, "Session", return_value=session), patch.object(module, "SiteOper") as site:
            site.return_value.get_by_domain.return_value = None
            result = plugin._run()
            self.assertEqual(result[0]["status"], "已结束")
            self.assertEqual(result[0]["reason"], "missing_from_list")
            data["ended_events"] = {url: {"reason": "missing_from_list"}}
            plugin._events = lambda _: [{"event_url": url}]
            self.assertEqual(plugin._run()[0]["status"], "成功")
            plugin._claim_event.assert_called_once()

    def test_sp_reappearance_clears_missing_end_marker(self):
        module = load("seedpooleventclaim")
        plugin = module.SeedpoolEventClaim()
        url = "https://seedpool.org/events/6"
        data = {"event_snapshots": {url: {"event_title": "Old", "status": "已结束", "days": [{"status": "待开放"}]}},
                "ended_events": {url: {"reason": "missing_from_list"}}}
        plugin.get_data = data.get
        plugin.save_data = lambda key, value: data.update({key: value})
        plugin._run = lambda: [{"event_url": url, "event_title": "Old", "status": "失败", "message": "fixture"}]
        plugin._schedule_retry = lambda *args: None
        plugin._notify = False
        plugin.claim_rewards()
        self.assertNotIn(url, data["ended_events"])
        self.assertEqual(data["event_snapshots"][url]["status"], "状态未知")

    def test_sp_failed_list_does_not_replace_last_successful_listing(self):
        module = load("seedpooleventclaim")
        plugin = module.SeedpoolEventClaim()
        plugin._cookie = "fixture=value"
        data = {"listed_events": {"urls": ["https://seedpool.org/events/6"]}}
        plugin.save_data = lambda key, value: data.update({key: value})
        plugin._request = MagicMock(side_effect=ValueError("fixture failure"))
        with patch.object(module.requests, "Session", return_value=MagicMock()), patch.object(module, "SiteOper") as site:
            site.return_value.get_by_domain.return_value = None
            with self.assertRaises(ValueError):
                plugin._run()
        self.assertEqual(data["listed_events"]["urls"], ["https://seedpool.org/events/6"])

    def test_versions_match_manifests(self):
        data = json.loads((ROOT / "package.v3.json").read_text(encoding="utf-8"))
        for folder, clsname in (("seedpooleventclaim", "SeedpoolEventClaim"), ("aithereventclaim", "AitherEventClaim")):
            self.assertEqual(getattr(load(folder), clsname).plugin_version, data[clsname]["version"])

    def test_known_rewards_are_simplified_unknown_rewards_preserved(self):
        with patch.dict(stubs, {"app.sdk.network": module("app.sdk.network", RequestUtils=MagicMock()),
                                "requests": module("requests", Session=MagicMock(), Response=object)}):
            for folder, clsname in (("seedpooleventclaim", "SeedpoolEventClaim"), ("aithereventclaim", "AitherEventClaim"), ("blueventclaim", "BLUEventClaim")):
                with self.subTest(folder=folder):
                    cls = getattr(load(folder), clsname)
                    self.assertEqual(cls._display_reward("11653 BON / 1 Freeleech token"), "BON 11,653 / FL Token 1")
                    self.assertEqual(cls._display_reward("mystery reward"), "mystery reward")


if __name__ == "__main__":
    unittest.main()
