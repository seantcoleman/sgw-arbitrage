"""ShopGoodwill login client uses the current website identity and payload."""

import unittest
from unittest.mock import Mock, patch

import shopgoodwill


class LoginClientTests(unittest.TestCase):
    def setUp(self):
        shopgoodwill._app_version_cache["hash"] = None
        shopgoodwill._app_version_cache["fetched_at"] = 0.0

    def tearDown(self):
        shopgoodwill._app_version_cache["hash"] = None
        shopgoodwill._app_version_cache["fetched_at"] = 0.0

    def test_session_uses_current_browser_identity(self):
        client = shopgoodwill.Shopgoodwill()
        headers = client.shopgoodwill_session.headers
        self.assertEqual(headers.get("User-Agent"), shopgoodwill.SGW_USER_AGENT)
        self.assertNotIn("Firefox/12.0", headers.get("User-Agent", ""))
        self.assertEqual(headers.get("Origin"), "https://shopgoodwill.com")
        self.assertEqual(headers.get("Referer"), "https://shopgoodwill.com/signin")

    def test_login_payload_uses_username_and_live_app_version(self):
        client = shopgoodwill.Shopgoodwill()
        captured = {}

        version_response = Mock()
        version_response.raise_for_status = Mock()
        version_response.json.return_value = {"hash": "livehash1234567890"}

        signin_response = Mock()
        login_response = Mock()
        login_response.json.return_value = {
            "message": "Success",
            "accessToken": "header.payload.sig",
        }

        def fake_get(url, *args, **kwargs):
            if url == shopgoodwill.SGW_VERSION_URL:
                return version_response
            return signin_response

        def fake_post(url, *args, **kwargs):
            captured["url"] = url
            captured["json"] = kwargs.get("json")
            return login_response

        client.shopgoodwill_session.get = fake_get
        client.shopgoodwill_session.post = fake_post

        with patch("shopgoodwill.raise_if_blocked"), patch("shopgoodwill.record_ok"):
            client.login("encrypted-user", "encrypted-pass")

        payload = captured["json"]
        self.assertEqual(captured["url"], shopgoodwill.Shopgoodwill.API_ROOT + "/SignIn/Login")
        self.assertEqual(payload["userName"], "encrypted-user")
        self.assertNotIn("username", payload)
        self.assertEqual(payload["password"], "encrypted-pass")
        self.assertEqual(payload["appVersion"], "livehash1234567890")
        self.assertEqual(payload["browser"], shopgoodwill.SGW_USER_AGENT.lower())
        self.assertNotIn("clientIpAddress", payload)


if __name__ == "__main__":
    unittest.main()
