"""Explicit upstream login redirects must not be reported as JSON parse failures."""
import json
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from backend.app.api.auth import check_login_status
from backend.app.services.order_service import OrderService
from backend.app.services.login_service import LoginService


class PassportRedirectTests(unittest.IsolatedAsyncioTestCase):
    async def test_passengers_redirect_to_passport_is_expired(self):
        def handle(request):
            if request.url.path == '/otn/passport':
                return httpx.Response(200, text='<html>passport</html>')
            return httpx.Response(302, headers={'location': '/otn/passport'})
        service = OrderService({})
        service._client = httpx.AsyncClient(transport=httpx.MockTransport(handle), follow_redirects=True)
        try:
            ok, rows, message = await service.query_passengers()
            self.assertFalse(ok)
            self.assertEqual(rows, [])
            self.assertIn('扫码登录', message)
            self.assertNotIn('非JSON', message)
        finally:
            await service.close()

    async def test_explicit_passport_marks_login_invalid(self):
        user = SimpleNamespace(id=9321, railway_username='fixture', username='fixture',
                               is_logged_in=True, login_time=None, session_expire_time=None,
                               session_data=json.dumps({'cookies': {'fixture': 'x'}, 'is_logged_in': True}))
        db = SimpleNamespace(commit=AsyncMock())
        def handle(request):
            if request.url.path == '/otn/passport':
                return httpx.Response(200, text='<html>passport</html>')
            return httpx.Response(302, headers={'location': '/otn/passport'})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), follow_redirects=True) as client:
            with patch.object(LoginService, '_load_session', return_value=False), patch.object(LoginService, 'get_client', AsyncMock(return_value=client)):
                result = await check_login_status(user.id, user, db)
                self.assertTrue(result.success)
                self.assertFalse(result.data.is_logged_in)
                db.commit.assert_awaited_once()
        LoginService._sessions.pop(str(user.id), None)


if __name__ == '__main__':
    unittest.main()
