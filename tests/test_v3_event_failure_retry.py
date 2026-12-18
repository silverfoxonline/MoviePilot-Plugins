"""Offline failure-retry tests; no tracker requests or real timers."""
import datetime
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from test_v3_orpheuseventclaim import stubs
from test_seedpooleventclaim import module

ROOT = Path(__file__).parents[1]
STUBS = dict(stubs)
STUBS["pytz"] = module("pytz", timezone=lambda _: datetime.timezone.utc, UTC=datetime.timezone.utc)
STUBS["requests"] = module("requests", Session=Mock(), Response=object)
STUBS["app.sdk.network"] = module("app.sdk.network", RequestUtils=Mock())
PLUGINS = {
    "blueventclaim": "BLUEventClaim",
    "seedpooleventclaim": "SeedpoolEventClaim",
    "aithereventclaim": "AitherEventClaim",
    "orpheuseventclaim": "OrpheusEventClaim",
    "happyfappyeventclaim": "HappyFappyEventClaim",
    "keepfrdseventclaim": "KeepFrdsEventClaim",
}


class FakeTimer:
    timers = []

    def __init__(self, interval, function):
        self.interval, self.function, self.cancelled = interval, function, False
        self.timers.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True

    def fire(self):
        if not self.cancelled:
            self.function()


class FailureRetryTest(unittest.TestCase):
    def test_blu_proxy_selection(self):
        spec = importlib.util.spec_from_file_location("blu_proxy", ROOT / "plugins.v3/blueventclaim/__init__.py")
        loaded = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, STUBS):
            spec.loader.exec_module(loaded)
        proxy = {"https": "http://proxy.invalid"}
        loaded.settings = types.SimpleNamespace(PROXY=proxy, USER_AGENT="test", TZ="UTC")
        loaded.SiteOper = Mock()
        loaded.RequestUtils = Mock(side_effect=RuntimeError("offline"))
        plugin = loaded.BLUEventClaim()
        form, defaults = plugin.get_form()
        self.assertFalse(defaults["use_proxy"])
        self.assertIn("use_proxy", str(form))
        plugin.update_config = Mock()
        plugin.get_data = Mock(return_value=None)
        for enabled, site, expected in [
            (False, None, None), (False, Mock(proxy=True), proxy), (True, None, proxy),
        ]:
            loaded.SiteOper.return_value.get_by_domain.return_value = site
            plugin.init_plugin({"cookie": "test", "use_proxy": enabled})
            plugin._save_config()
            self.assertEqual(plugin.update_config.call_args.args[0]["use_proxy"], enabled)
            with self.assertRaisesRegex(RuntimeError, "offline"):
                plugin._do_claim()
            self.assertEqual(loaded.RequestUtils.call_args.kwargs["proxies"], expected)
        loaded.settings.PROXY = None
        loaded.RequestUtils.reset_mock()
        self.assertIn("代理", plugin._do_claim()["message"])
        loaded.RequestUtils.assert_not_called()

    def test_blu_notifies_when_retry_confirms_already_claimed(self):
        spec = importlib.util.spec_from_file_location("blu_retry_notification", ROOT / "plugins.v3/blueventclaim/__init__.py")
        loaded = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, STUBS):
            spec.loader.exec_module(loaded)
        plugin = loaded.BLUEventClaim()
        data = {}
        plugin.get_data = data.get
        plugin.save_data = lambda key, value: data.update({key: value})
        plugin.get_config = Mock(return_value={})
        plugin.update_config = Mock()
        plugin.post_message = Mock()
        plugin.init_plugin({"failure_retries": 3, "notify": True})
        days = [{"date": "Dec 12", "status": "已领取", "rewards": ["100 BON"]}]
        values = [{"status": "失败", "message": "response lost"},
                  {"status": "已领取", "message": "已确认", "reward": "100 BON",
                   "event_title": "BLU Event", **plugin._summarize_days(days)}]
        FakeTimer.timers = []
        with patch.object(loaded.threading, "Timer", FakeTimer), patch.object(plugin, "_do_claim", side_effect=values), \
             patch.object(loaded.BLUEventClaim, "_notification_activity_status", return_value="进行中"):
            plugin._claim_reward()
            self.assertEqual(plugin.post_message.call_count, 1)
            FakeTimer.timers[0].fire()
            self.assertEqual(plugin.post_message.call_count, 2)
            text = plugin.post_message.call_args.kwargs["text"]
            self.assertIn("本次执行：已领取", text)
            self.assertIn("领取内容：BON 100", text)
        plugin.stop_service()

    def test_retry_rechecks_and_stops_when_already_claimed(self):
        for folder, name in PLUGINS.items():
            with self.subTest(plugin=name):
                spec = importlib.util.spec_from_file_location("claimed_" + folder, ROOT / "plugins.v3" / folder / "__init__.py")
                loaded = importlib.util.module_from_spec(spec)
                with patch.dict(sys.modules, STUBS):
                    spec.loader.exec_module(loaded)
                plugin = getattr(loaded, name)()
                data = {}
                plugin.get_config = Mock(return_value={})
                plugin.update_config = Mock()
                plugin.get_data = data.get
                plugin.save_data = lambda key, value: data.update({key: value})
                plugin.post_message = Mock()
                plugin.init_plugin({"failure_retries": 3, "notify": False})
                callback = "_claim_reward" if folder == "blueventclaim" else "claim_rewards"
                worker = "_do_claim" if folder == "blueventclaim" else "_run"
                values = [{"status": "失败", "message": "response lost"}, {"status": "已领取", "message": "confirmed"}]
                if folder in ("seedpooleventclaim", "aithereventclaim"):
                    values = [[{"event_title": "test", **v}] for v in values]
                FakeTimer.timers = []
                with patch.object(loaded.threading, "Timer", FakeTimer), patch.object(plugin, worker, side_effect=values) as run:
                    getattr(plugin, callback)()
                    FakeTimer.timers[0].fire()
                    self.assertEqual(run.call_count, 2)
                    self.assertEqual(len(FakeTimer.timers), 1)
                plugin.stop_service()

    def test_failure_runs_at_most_three_retries_then_stops(self):
        for folder, name in PLUGINS.items():
            with self.subTest(plugin=name):
                spec = importlib.util.spec_from_file_location("flow_" + folder, ROOT / "plugins.v3" / folder / "__init__.py")
                loaded = importlib.util.module_from_spec(spec)
                with patch.dict(sys.modules, STUBS):
                    spec.loader.exec_module(loaded)
                plugin = getattr(loaded, name)()
                data = {}
                plugin.get_config = Mock(return_value={})
                plugin.update_config = Mock()
                plugin.get_data = data.get
                plugin.save_data = lambda key, value: data.update({key: value})
                plugin.post_message = Mock()
                plugin.init_plugin({"failure_retries": 3, "notify": False})
                callback = "_claim_reward" if folder == "blueventclaim" else "claim_rewards"
                worker = "_do_claim" if folder == "blueventclaim" else "_run"
                value = {"status": "失败", "message": "simulated failure"}
                if folder in ("seedpooleventclaim", "aithereventclaim"):
                    value = [{"event_title": "test", **value}]
                FakeTimer.timers = []
                with patch.object(loaded.threading, "Timer", FakeTimer), patch.object(plugin, worker, return_value=value) as run:
                    getattr(plugin, callback)()
                    for index in range(3):
                        self.assertEqual(len(FakeTimer.timers), index + 1)
                        FakeTimer.timers[index].fire()
                    self.assertEqual(run.call_count, 4)
                    self.assertEqual(len(FakeTimer.timers), 3)
                plugin.stop_service()

    def test_all_plugins_count_stop_and_configuration(self):
        for folder, name in PLUGINS.items():
            with self.subTest(plugin=name):
                spec = importlib.util.spec_from_file_location("retry_" + folder, ROOT / "plugins.v3" / folder / "__init__.py")
                loaded = importlib.util.module_from_spec(spec)
                with patch.dict(sys.modules, STUBS):
                    spec.loader.exec_module(loaded)
                plugin = getattr(loaded, name)()
                plugin.get_config = Mock(return_value={})
                plugin.update_config = Mock()
                plugin.init_plugin({"failure_retries": 3})
                form, defaults = plugin.get_form()
                self.assertEqual(defaults["failure_retries"], 3)
                self.assertIn("failure_retries", str(form))
                callback = "_claim_reward" if folder == "blueventclaim" else "claim_rewards"
                with patch.object(loaded.threading, "Timer", FakeTimer), patch.object(plugin, callback) as run:
                    FakeTimer.timers = []
                    plugin._schedule_failure_retry(False)
                    self.assertFalse(FakeTimer.timers)
                    plugin._schedule_failure_retry(True)
                    first = FakeTimer.timers[-1]
                    self.assertEqual(first.interval, 120)
                    plugin._schedule_failure_retry(True)
                    self.assertEqual(len(FakeTimer.timers), 1)
                    first.fire()
                    run.assert_called_once_with(failure_attempt=1)
                    plugin._schedule_failure_retry(True, 3)
                    self.assertEqual(len(FakeTimer.timers), 1)
                    plugin._schedule_failure_retry(True, 1)
                    pending = FakeTimer.timers[-1]
                    plugin._schedule_failure_retry(False)
                    self.assertTrue(pending.cancelled)
                    plugin._schedule_failure_retry(True)
                    pending = FakeTimer.timers[-1]
                    plugin.stop_service()
                    self.assertTrue(pending.cancelled)
                    pending.fire()
                    self.assertEqual(run.call_count, 1)
                plugin.init_plugin({"failure_retries": 0})
                with patch.object(loaded.threading, "Timer", FakeTimer):
                    FakeTimer.timers = []
                    plugin._schedule_failure_retry(True)
                    self.assertFalse(FakeTimer.timers)


if __name__ == "__main__":
    unittest.main()
