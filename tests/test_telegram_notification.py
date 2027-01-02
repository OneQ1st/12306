import asyncio
import copy
import unittest
from unittest.mock import Mock, patch

import requests
from fastapi import HTTPException
from backend.app.utils import notify
from backend.app.api import config as config_api


class TelegramTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {'TG_BOT_TOKEN': 'fixture-token', 'TG_USER_ID': '-10012345',
                    'ENABLE_TELEGRAM': True, 'HITOKOTO': 'false'}

    def response(self, payload=None, status=200):
        return Mock(status_code=status, json=Mock(return_value=payload if payload is not None else {'ok': True}))

    @patch.object(notify.requests, 'post')
    def test_body_and_official_host(self, post):
        post.return_value = self.response()
        notify.telegram_bot('测试', '内容', self.cfg)
        kw = post.call_args.kwargs
        self.assertEqual(kw['url'], 'https://api.telegram.org/botfixture-token/sendMessage')
        self.assertEqual(kw['json']['chat_id'], '-10012345')
        self.assertNotIn('params', kw)
        self.assertEqual(kw['timeout'], (5, 15))

    @patch.object(notify.requests, 'post')
    def test_long_emoji_message(self, post):
        post.return_value = self.response()
        notify.telegram_bot('标题', '😀' * 4500, self.cfg)
        texts = [c.kwargs['json']['text'] for c in post.call_args_list]
        self.assertEqual(''.join(texts), '标题\n\n' + '😀' * 4500)
        self.assertTrue(all(len(t.encode('utf-16-le')) // 2 <= 4096 for t in texts))

    @patch.object(notify.requests, 'post')
    def test_custom_host_and_proxy_no_mutation(self, post):
        post.return_value = self.response()
        self.cfg.update(TG_API_HOST='https://tg.example.test/', TG_PROXY_HOST='proxy.test', TG_PROXY_PORT=3128, TG_PROXY_AUTH='user:fixture')
        before = copy.deepcopy(self.cfg)
        notify.telegram_bot('test', 'content', self.cfg)
        self.assertEqual(self.cfg, before)
        self.assertEqual(post.call_args.kwargs['url'], 'https://tg.example.test/botfixture-token/sendMessage')
        self.assertEqual(post.call_args.kwargs['proxies']['https'], 'http://' + self.cfg['TG_PROXY_AUTH'] + '@proxy.test:3128')

    @patch.object(notify.requests, 'post')
    def test_disabled_booleans_and_strings(self, post):
        for value in (False, 'false', '0', 0):
            self.cfg['ENABLE_TELEGRAM'] = value
            self.assertEqual(notify.add_notify_function(self.cfg), [])
        post.assert_not_called()

    @patch.object(notify.requests, 'post')
    def test_reject_http_api_host(self, post):
        self.cfg['TG_API_HOST'] = 'http://tg.example.test'
        with self.assertRaises(ValueError):
            notify.telegram_bot('test', 'content', self.cfg)
        post.assert_not_called()

    @patch.object(notify.requests, 'post')
    def test_api_false_http_error_json_error_and_network(self, post):
        cases = [self.response({'ok': False}), self.response(status=401), Mock(status_code=200, json=Mock(side_effect=ValueError('fixture-token')))]
        for response in cases:
            post.side_effect = None
            post.return_value = response
            with self.assertRaises(RuntimeError) as raised:
                notify.send('test', 'content', ignore_default_config=True, **self.cfg)
            self.assertNotIn('fixture-token', str(raised.exception))
        post.side_effect = requests.Timeout('https://example.test/botfixture-token')
        with self.assertRaises(RuntimeError) as raised:
            notify.telegram_bot('test', 'content', self.cfg)
        self.assertNotIn('fixture-token', str(raised.exception))

    def test_missing_fields_no_false_success(self):
        self.cfg.pop('TG_USER_ID')
        with self.assertRaises(ValueError):
            notify.send('test', 'content', ignore_default_config=True, **self.cfg)


class NotificationAPITests(unittest.IsolatedAsyncioTestCase):
    async def test_test_endpoint_propagates_delivery_failure(self):
        with patch.object(config_api.notify, 'send', side_effect=RuntimeError('delivery failed')):
            with self.assertRaises(HTTPException) as raised:
                await config_api.test_notification({}, None)
            self.assertEqual(raised.exception.status_code, 500)

    async def test_test_endpoint_does_not_block_event_loop(self):
        loop_thread = __import__('threading').get_ident()
        threads = []
        with patch.object(config_api.notify, 'send', side_effect=lambda *a, **k: threads.append(__import__('threading').get_ident())):
            result = await config_api.test_notification({}, None)
        self.assertTrue(result['success'])
        self.assertNotEqual(threads, [loop_thread])


if __name__ == '__main__':
    unittest.main()
