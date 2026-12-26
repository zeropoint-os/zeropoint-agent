"""CLI Resolve polling: parked states return instead of looping forever."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from zeropoint_agent import cli


def _response(status):
    response = MagicMock()
    response.json.return_value = {"status": status}
    return response


class ResolvePollingTests(unittest.TestCase):
    def test_polling_returns_when_resolve_parks_waiting_for_reboot(self):
        submitted = _response("queued")
        polls = [_response("running"), _response("waiting")]
        with patch.object(cli.requests, "get", side_effect=polls) as get, \
                patch.object(cli.time, "sleep"):
            result = cli._wait_remote_resolve(
                "POST", "/api/graph/resolve", submitted,
            )

        self.assertEqual(result.json()["status"], "waiting")
        self.assertEqual(get.call_count, 2)

    def test_submit_that_is_already_parked_is_not_polled(self):
        for status in ("waiting", "paused"):
            with self.subTest(status=status):
                self.assertFalse(cli._should_wait_for_resolve(
                    "POST", "/api/graph/resolve", {"status": status},
                ))
        self.assertTrue(cli._should_wait_for_resolve(
            "POST", "/api/graph/resolve", {"status": "running"},
        ))


if __name__ == "__main__":
    unittest.main()
