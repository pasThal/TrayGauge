import threading
import unittest
from unittest import mock

import traygauge


class _ClaudeClient:
    def __init__(self) -> None:
        self.providers = {"claude": {"plan": "Free"}}

    def fetch_session(self, _key, _config):
        return {
            "provider": "claude",
            "plan": "Free",
            "windows": [],
            "message": "Claude does not provide usage percentages for this plan",
            "raw": {},
        }


class ProviderStateTests(unittest.TestCase):
    def test_claude_unavailable_plan_is_a_notice_not_an_error(self) -> None:
        app = traygauge.TrayGaugeTrayApp.__new__(traygauge.TrayGaugeTrayApp)
        app.client = _ClaudeClient()
        app.session_lock = threading.Lock()
        app.stop_event = threading.Event()
        app.refresh_errors = {"claude": "Refresh failed"}
        app.provider_notices = {}
        app.quotas = {
            "claude": traygauge.ProviderQuota("claude", "Claude", "Pro", 50, 50),
        }
        app.last_changed_key = None
        app.update_icons = mock.Mock()

        delay = app.poll_once("claude")

        self.assertEqual(delay, app.CLAUDE_REFRESH_SECONDS)
        self.assertNotIn("claude", app.refresh_errors)
        self.assertIn("claude", app.provider_notices)
        self.assertNotIn("claude", app.quotas)

    def test_provider_without_percentages_is_not_selected_as_active(self) -> None:
        app = traygauge.TrayGaugeTrayApp.__new__(traygauge.TrayGaugeTrayApp)
        app.quotas = {
            "claude": traygauge.ProviderQuota("claude", "Claude", "Free", None, None),
        }
        app.last_changed_key = "claude"

        self.assertIsNone(app._active_key())


if __name__ == "__main__":
    unittest.main()
