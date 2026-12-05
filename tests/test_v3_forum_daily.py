import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from test_seedpooleventclaim import STUBS, module

ROOT = Path(__file__).parents[1]
stubs = dict(STUBS)
stubs.update({
    'app.sdk': module('app.sdk'),
    'app.sdk.config': module('app.sdk.config', settings=types.SimpleNamespace(TZ='Asia/Shanghai', USER_AGENT='test', PROXY={})),
    'app.sdk.logging': module('app.sdk.logging', logger=Mock()),
    'app.sdk.plugin': module('app.sdk.plugin', _PluginBase=object),
    'app.schemas.types': module('app.schemas.types', MessageType=types.SimpleNamespace(SiteMessage='site')),
})

def load(folder, cls):
    spec = importlib.util.spec_from_file_location(folder, ROOT / 'plugins.v3' / folder / '__init__.py')
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, stubs):
        spec.loader.exec_module(mod)
    return mod, getattr(mod, cls)

def response(text='', data=None, code=200):
    return types.SimpleNamespace(text=text, status_code=code, json=lambda: data)

READY = '<html><div>每日登录奖励</div><input onclick="location.href=\'/mission/daily/redeem?once=123\'"></html>'
CLAIMED = '<html><div>每日登录奖励已领取</div></html>'

class ForumDailyTest(unittest.TestCase):
    def setUp(self):
        self.vm, self.V2 = load('v2exsign', 'V2EXSign')
        self.nm, self.NL = load('nodelocsign', 'NodeLocSign')

    def run_with(self, mod, cls, gets, post=None):
        plugin = cls(); plugin._cookie = 'fixture=example'
        session = Mock(); session.headers = {}; session.proxies = {}
        session.get.side_effect = gets
        if post is not None: session.post.return_value = post
        manager = Mock(); manager.__enter__ = Mock(return_value=session); manager.__exit__ = Mock(return_value=False)
        with patch.object(mod.requests, 'Session', return_value=manager):
            result = plugin._run()
        return result, session

    def test_v2ex_claim_and_verify(self):
        result, session = self.run_with(self.vm, self.V2, [response(READY), response(code=302), response(CLAIMED)])
        self.assertEqual(result['status'], '签到成功')
        self.assertEqual(session.get.call_count, 3)
        self.assertTrue(session.get.call_args_list[1].args[0].startswith('https://www.v2ex.com/mission/daily/redeem?once='))

    def test_v2ex_already_and_unknown(self):
        result, session = self.run_with(self.vm, self.V2, [response(CLAIMED)])
        self.assertEqual(result['status'], '已签到')
        self.assertEqual(session.get.call_count, 1)
        for text in ('<html><input type="password"></html>', '<html>未确认</html>', READY.replace('once=123', 'once=abc')):
            with self.assertRaises(ValueError): self.V2._v2ex_page(text)

    def test_nodeloc_check_status_post_and_verify(self):
        result, session = self.run_with(self.nm, self.NL, [response(data={'checked_in_today': False}), response(data={'checked_in_today': True})], response(data={'points': 5, 'balance': 20}))
        self.assertEqual(result['reward'], '5 能量')
        session.post.assert_called_once()
        self.assertTrue(session.post.call_args.kwargs['headers']['Idempotency-Key'])

    def test_nodeloc_already_and_unrecognized(self):
        result, session = self.run_with(self.nm, self.NL, [response(data={'checked_in_today': True})])
        self.assertEqual(result['status'], '已签到'); session.post.assert_not_called()
        with self.assertRaises(ValueError): self.run_with(self.nm, self.NL, [response(data={})])
        with self.assertRaises(ValueError): self.run_with(self.nm, self.NL, [response(data={'checked_in_today': False}), response(data={'checked_in_today': False})], response(data={'points': 5}))

    def test_notification_and_form_show_existing_data(self):
        for cls in (self.V2, self.NL):
            plugin = cls()
            for status, expected in (('签到成功', '✅'), ('已签到', 'ℹ️'), ('签到失败', '❌')):
                title, text = plugin._notification({'status': status, 'date': '2026-12-06 09:00:00', 'reward': '10 铜币', 'message': '测试'})
                self.assertIn(expected, title)
                self.assertIn('🕐 时间：2026-12-06 09:00:00', text)
                self.assertIn('🎁 获得：10 铜币', text)
            form, defaults = plugin.get_form()
            rows = form[0]['content']
            self.assertEqual([row['component'] for row in rows], ['VRow'] * 4)
            self.assertEqual(rows[1]['content'][0]['content'][0]['props']['model'], 'cookie')
            self.assertFalse(defaults['onlyonce'])
            plugin.get_data = lambda key: [{'date': '2026-12-06', 'status': '签到成功', 'reward': '10 铜币', 'message': '完成'}]
            page = str(plugin.get_page())
            self.assertIn('VChip', page)
            self.assertIn('10 铜币', page)

if __name__ == '__main__': unittest.main()
