"""ShopGoodwill login backoff after a blocked SignIn/Login."""

import os
import tempfile
import time
import unittest

import sgw_login_gate as gate
from bid_sniper import BidSniper


class LoginGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "gate.json")
        os.environ["SGW_LOGIN_GATE_PATH"] = self.state
        os.environ["SGW_LOGIN_BACKOFF_SECONDS"] = "120"
        gate._STATE_PATH = self.state

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("SGW_LOGIN_GATE_PATH", None)
        os.environ.pop("SGW_LOGIN_BACKOFF_SECONDS", None)

    def test_blocked_login_stops_retries_until_backoff_ends(self):
        self.assertFalse(gate.is_blocked())
        gate.record_blocked()
        self.assertTrue(gate.is_blocked())
        with self.assertRaises(gate.SgwLoginBlocked) as raised:
            gate.raise_if_blocked()
        self.assertIn("blocked the login", str(raised.exception))
        self.assertGreater(gate.blocked_until(), time.time() + 60)

    def test_successful_login_clears_the_block(self):
        gate.record_blocked()
        gate.record_ok()
        self.assertFalse(gate.is_blocked())
        gate.raise_if_blocked()

    def test_waf_403_is_not_treated_as_a_bad_password(self):
        self.assertTrue(
            gate.is_blocked_error(
                Exception(
                    "403 Client Error: Forbidden for url: "
                    "https://buyerapi.shopgoodwill.com/api/SignIn/Login"
                )
            )
        )
        self.assertFalse(gate.is_blocked_error(Exception("Invalid credentials")))
        self.assertFalse(
            BidSniper._is_auth_failure(
                Exception(
                    "403 Client Error: Forbidden for url: "
                    "https://buyerapi.shopgoodwill.com/api/SignIn/Login"
                )
            )
        )
        self.assertTrue(BidSniper._is_auth_failure(Exception("Invalid credentials")))


if __name__ == "__main__":
    unittest.main()
