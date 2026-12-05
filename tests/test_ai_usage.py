import http.cookiejar
import unittest
from unittest import mock

import ai_usage


def response_cookie(name: str, value: str, domain: str) -> http.cookiejar.Cookie:
    return http.cookiejar.Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=True,
        domain_initial_dot=domain.startswith("."),
        path="/",
        path_specified=True,
        secure=True,
        expires=None,
        discard=True,
        comment=None,
        comment_url=None,
        rest={},
    )


class SessionCookieTests(unittest.TestCase):
    def test_rotated_provider_cookie_is_retained(self) -> None:
        cfg = {"url": "https://claude.ai/api/usage", "cookie": "session=old; other=keep"}
        jar = http.cookiejar.CookieJar()
        jar.set_cookie(response_cookie("session", "new", ".claude.ai"))

        ai_usage._merge_response_cookies(cfg, jar)

        self.assertEqual(cfg["cookie"], "session=new; other=keep")

    def test_cross_domain_redirect_cookie_is_rejected(self) -> None:
        cfg = {"url": "https://claude.ai/api/usage", "cookie": "session=original"}
        jar = http.cookiejar.CookieJar()
        jar.set_cookie(response_cookie("session", "attacker", ".example.com"))

        ai_usage._merge_response_cookies(cfg, jar)

        self.assertEqual(cfg["cookie"], "session=original")


class ProviderRetryTests(unittest.TestCase):
    def test_chatgpt_renews_after_403(self) -> None:
        client = ai_usage.MultiAIUsageClient(config_path=None)
        cfg = {"url": ai_usage.CHATGPT_USAGE_URL, "headers": {}, "cookie": "session=x"}
        raw = {"rate_limit": {"primary_window": {"used_percent": 12}}}

        with (
            mock.patch.object(
                ai_usage,
                "_session_get_json",
                side_effect=[ai_usage.UsageHTTPError(403), raw],
            ) as request,
            mock.patch.object(ai_usage, "_renew_chatgpt_session", return_value=True) as renew,
        ):
            result = client.fetch_session("chatgpt", cfg)

        self.assertEqual(result["windows"][0]["used_percent"], 12)
        self.assertEqual(request.call_count, 2)
        renew.assert_called_once_with(cfg)

    def test_gemini_discovery_miss_does_not_end_watcher(self) -> None:
        class Window:
            def __init__(self) -> None:
                self.results = iter(
                    [
                        {"status": -1},
                        {"status": 200, "current_used": 20, "weekly_used": 40, "plan": "PRO"},
                    ]
                )

            def evaluate_js(self, _script):
                return next(self.results)

        class Stopped:
            value = False

            def is_set(self):
                return self.value

            def wait(self, _seconds):
                return self.value

        stopped = Stopped()
        updates = []

        def emit(update):
            updates.append(update)
            if update.get("live"):
                stopped.value = True

        ai_usage._watch_gemini_usage(Window(), emit, stopped, {"plan": "PRO"}, interval=15)

        self.assertEqual(len(updates), 1)
        self.assertTrue(updates[0]["live"])
        self.assertEqual(updates[0]["current_used"], 20)

    def test_gemini_failed_query_falls_back_to_rendered_page(self) -> None:
        class Window:
            def evaluate_js(self, script):
                if script == ai_usage.GEMINI_LIVE_SCRIPT:
                    return {"status": 0}
                if script == "location.reload()":
                    return None
                return {"current_used": 25, "weekly_used": 50, "plan": "PRO"}

        class Stopped:
            value = False

            def is_set(self):
                return self.value

            def wait(self, _seconds):
                return self.value

        stopped = Stopped()
        updates = []

        def emit(update):
            updates.append(update)
            if update.get("live"):
                stopped.value = True

        ai_usage._watch_gemini_usage(Window(), emit, stopped, {"plan": "PRO"}, interval=15)

        self.assertEqual(updates[0]["current_used"], 25)
        self.assertEqual(updates[0]["weekly_used"], 50)
        self.assertTrue(updates[0]["live"])


class ClaudeNormalizationTests(unittest.TestCase):
    def test_free_plan_without_dashboard_is_not_a_refresh_failure(self) -> None:
        client = ai_usage.MultiAIUsageClient(config_path=None)

        result = client._normalize_claude({
            "five_hour": None,
            "seven_day": None,
            "member_dashboard_available": False,
        })

        self.assertEqual(result["plan"], "Free")
        self.assertEqual(result["windows"], [])
        self.assertIn("unavailable", result["message"].lower())


if __name__ == "__main__":
    unittest.main()
