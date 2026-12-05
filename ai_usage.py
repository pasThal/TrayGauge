#!/usr/bin/env python3
"""Multi-provider AI usage monitor (ChatGPT & Claude) with Windows tray mode.

Supports:
  - ChatGPT (https://chatgpt.com/backend-api/wham/usage)
  - Claude  (https://claude.ai/api/organizations/{org_id}/usage)

Credentials can be captured via:
  1. Ephemeral private WebView2 login (--login), held strictly in RAM and never
     written to disk (requires `pip install pywebview`).
  2. Optional local config file (usage_config.json) via --import-curl.

Run `--tray` for a Windows system-tray / taskbar icon (`pip install pystray pillow`).
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import ctypes.wintypes
import http.cookiejar
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

DEFAULT_CONFIG_PATH = Path(__file__).with_name("usage_config.json")
CHATGPT_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CHATGPT_SESSION_URL = "https://chatgpt.com/api/auth/session"
CLAUDE_ORGS_URL = "https://claude.ai/api/organizations"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
)


def _unescape_cmd_curl(text: str) -> str:
    """Convert Windows cmd.exe 'Copy as cURL (cmd)' escapes to plain text."""
    text = re.sub(r"\^\r?\n", " ", text)
    text = text.replace("^%^", "%")
    text = re.sub(r"\^(.)", r"\1", text)
    text = text.replace('\\"', '"')
    return text


def parse_curl_command(curl_text: str, default_url: str = CHATGPT_USAGE_URL) -> dict[str, Any]:
    """Parse a browser DevTools cURL command (Windows cmd or bash) into config."""
    raw = curl_text.strip()
    if "^" in raw and ("^\r" in raw or "^\n" in raw or '^"' in raw):
        raw = _unescape_cmd_curl(raw)
    else:
        raw = re.sub(r"\\\r?\n", " ", raw)

    url_match = re.search(r'(?:--url\s+|^curl\s+)(["\']?)(https?://\S+?)\1(?:\s|$)', raw)
    url = url_match.group(2) if url_match else default_url

    headers: dict[str, str] = {}
    for _quote, body in re.findall(r"""-H\s+(["'])(.*?)\1(?=\s+-|\s+https?://|\s*$)""", raw):
        if ":" in body:
            k, v = body.split(":", 1)
            headers[k.strip().lower()] = v.strip()

    cookie = ""
    cookie_match = re.search(
        r"""(?:-b|--cookie)\s+(["'])(.*?)\1(?=\s+-|\s+https?://|\s*$)""",
        raw,
        re.DOTALL,
    )
    if cookie_match:
        cookie = cookie_match.group(2).strip()

    if "cookie" in headers and not cookie:
        cookie = headers.pop("cookie")

    return {"url": url, "headers": headers, "cookie": cookie}


def decode_jwt_claims(auth_header: str) -> dict[str, Any]:
    """Decode JWT payload claims without verifying signature."""
    token = auth_header.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload_b64 + padding)
        return json.loads(decoded.decode("utf-8"))
    except Exception:
        return {}


def format_timestamp(ts: int | float | str | None) -> str:
    """Format a Unix timestamp or ISO-8601 string into local human-readable time."""
    if ts is None:
        return "unknown"
    try:
        if isinstance(ts, str) and not ts.replace(".", "", 1).isdigit():
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
        else:
            dt = datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone()
        return dt.strftime("%Y-%m-%d %H:%M:%S %Z")
    except Exception:
        return str(ts)


def format_duration(seconds: int | float | None) -> str:
    """Format seconds into a compact human-readable duration."""
    if seconds is None:
        return "unknown"
    secs = max(0, int(round(float(seconds))))
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if mins:
        parts.append(f"{mins}m")
    if not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


class UsageHTTPError(RuntimeError):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status


def valid_usage_percent(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value <= 100 and math.isfinite(value)


def _http_get_json(
    url: str,
    headers: dict[str, str],
    cookie: str = "",
    backend: str = "auto",
    timeout: int = 8,
    response_cookies: http.cookiejar.CookieJar | None = None,
) -> Any:
    """Perform a GET request returning parsed JSON, with optional curl fallback on 403."""
    headers = {"cache-control": "no-cache", **headers}

    def _via_urllib() -> Any:
        req_headers = dict(headers)
        if cookie:
            req_headers["cookie"] = cookie
        req = urllib.request.Request(url, headers=req_headers, method="GET")
        try:
            if response_cookies is None:
                response = urllib.request.urlopen(req, timeout=timeout)
            else:
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(response_cookies))
                response = opener.open(req, timeout=timeout)
            with response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise UsageHTTPError(exc.code) from exc

    def _via_curl() -> Any:
        curl_bin = shutil.which("curl.exe") or shutil.which("curl")
        if not curl_bin:
            raise RuntimeError("curl executable not found on PATH.")
        cmd = [curl_bin, "-sS", "--max-time", str(timeout), "-w", "\n%{http_code}", url]
        for k, v in headers.items():
            cmd.extend(["-H", f"{k}: {v}"])
        if cookie:
            cmd.extend(["-b", cookie])
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout + 2,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if proc.returncode != 0:
            raise RuntimeError(f"curl failed with exit code {proc.returncode}")
        body, _, status_str = proc.stdout.rpartition("\n")
        status_code = int(status_str.strip()) if status_str.strip().isdigit() else 0
        if not 200 <= status_code < 300:
            raise UsageHTTPError(status_code)
        return json.loads(body)

    if backend == "urllib":
        return _via_urllib()
    if backend == "curl":
        return _via_curl()
    try:
        return _via_urllib()
    except UsageHTTPError as exc:
        if exc.status == 403 and (shutil.which("curl.exe") or shutil.which("curl")):
            return _via_curl()
        raise


def _renew_chatgpt_session(cfg: dict[str, Any]) -> bool:
    cookie = cfg.get("cookie", "")
    saved_cookies = dict(
        (name.strip(), value)
        for name, sep, value in (part.strip().partition("=") for part in cookie.split(";"))
        if sep
    )
    if not any("next-auth.session-token" in name for name in saved_cookies):
        return False

    jar = http.cookiejar.CookieJar()
    session = _http_get_json(
        CHATGPT_SESSION_URL,
        headers={"accept": "application/json", "user-agent": DEFAULT_USER_AGENT},
        cookie=cookie,
        backend="urllib",
        response_cookies=jar,
    )
    token = session.get("accessToken") if isinstance(session, dict) else None
    if not isinstance(token, str) or not token:
        return False

    rotated = {
        item.name: item.value
        for item in jar
        if item.domain.lstrip(".") == "chatgpt.com" and "next-auth.session-token" in item.name
    }
    if rotated:
        saved_cookies = {name: value for name, value in saved_cookies.items() if "next-auth.session-token" not in name}
        saved_cookies.update(rotated)
        cfg["cookie"] = "; ".join(f"{name}={value}" for name, value in saved_cookies.items())
    cfg["headers"] = {**cfg.get("headers", {}), "authorization": f"Bearer {token}"}
    return True


def _merge_response_cookies(
    cfg: dict[str, Any], jar: http.cookiejar.CookieJar, request_url: str | None = None,
) -> None:
    """Persist cookies rotated by a provider without leaking redirect cookies."""
    hostname = (urlsplit(str(request_url or cfg.get("url") or "")).hostname or "").lower()
    saved = {
        name.strip(): value
        for name, sep, value in (part.strip().partition("=") for part in str(cfg.get("cookie") or "").split(";"))
        if sep
    }
    changed = False
    for item in jar:
        domain = item.domain.lstrip(".").lower()
        if hostname and domain and hostname != domain and not hostname.endswith("." + domain):
            continue
        if saved.get(item.name) != item.value:
            saved[item.name] = item.value
            changed = True
    if changed:
        cfg["cookie"] = "; ".join(f"{name}={value}" for name, value in saved.items())


def _session_get_json(
    url: str, cfg: dict[str, Any], headers: dict[str, str], backend: str,
) -> Any:
    """Fetch JSON and retain any session-cookie rotations returned by the provider."""
    jar = http.cookiejar.CookieJar()
    try:
        return _http_get_json(
            url,
            headers=headers,
            cookie=str(cfg.get("cookie") or ""),
            backend=backend,
            response_cookies=jar,
        )
    finally:
        _merge_response_cookies(cfg, jar, url)


def _extract_cookie_dict(window: Any) -> dict[str, str]:
    cookies_map: dict[str, str] = {}
    try:
        cookies = window.get_cookies() or []
    except Exception:
        cookies = []
    for item in cookies:
        if hasattr(item, "items"):
            for name, morsel in item.items():
                cookies_map[name] = morsel.value
    return cookies_map


def _centered_desktop_window_box(width: int = 620, height: int = 440) -> dict[str, Any]:
    """Return compact frameless window kwargs."""
    return {"width": width, "height": height, "frameless": True, "easy_drag": True}


def _center_window_win32(title: str) -> None:
    """Wait up to 3s for pywebview window handle, then resize & center in work area."""
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        hwnd = 0
        for _ in range(30):
            hwnd = user32.FindWindowW(None, title)
            if hwnd:
                break
            time.sleep(0.1)
        if not hwnd:
            return
        rect = ctypes.wintypes.RECT()
        if user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            wl, wt, wr, wb = rect.left, rect.top, rect.right, rect.bottom
        else:
            wl, wt = 0, 0
            wr, wb = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
        work_w = wr - wl
        work_h = wb - wt

        w = int(work_w * 0.54)
        h = int(work_h * 0.68)
        x = wl + (work_w - w) // 2
        y = wt + (work_h - h) // 2
        user32.SetWindowPos(hwnd, 0, x, y, w, h, 0x0004 | 0x0040)
    except Exception:
        pass


def _windows_apps_dark_mode() -> bool:
    """Return True if Windows AppsUseLightTheme is 0 (Dark Mode)."""
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return val == 0
    except Exception:
        return False


def _configure_webview_theme(force_dark: bool = False) -> str:
    """Set Edge WebView2 dark/light preference and return window background hex."""
    dark = force_dark or _windows_apps_dark_mode()
    if dark:
        os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
            "--force-dark-mode --enable-features=WebContentsForceDark"
        )
        return "#121212"
    os.environ.pop("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", None)
    return "#FFFFFF"


def login_chatgpt_ephemeral(timeout_seconds: int = 300) -> dict[str, Any]:
    """Open a private WebView2 window to chatgpt.com and capture token + cookies in RAM."""
    try:
        import webview
    except ImportError as exc:
        raise RuntimeError("Ephemeral login requires 'pywebview' (`pip install pywebview`).") from exc

    result: dict[str, Any] = {}
    done = threading.Event()

    def _poll(window: Any) -> None:
        _center_window_win32("Sign in to ChatGPT (In-Memory Session)")
        deadline = time.monotonic() + timeout_seconds
        clicked_login = False
        while not done.is_set() and time.monotonic() < deadline:
            try:
                current_url = window.get_current_url() or ""
                # Inject Escape-to-close and a discreet top-right close button for frameless window
                window.evaluate_js(
                    """
                    (() => {
                      if (window.__chargegpt_esc_bound) return;
                      window.__chargegpt_esc_bound = true;
                      window.addEventListener('keydown', e => {
                        if (e.key === 'Escape') window.__chargegpt_close_req = true;
                      });
                      const b = document.createElement('button');
                      b.textContent = '✕';
                      b.title = 'Close (Esc)';
                      b.style.cssText = 'position:fixed;top:12px;right:16px;z-index:2147483647;background:rgba(40,40,45,0.75);color:#ececec;border:1px solid #555;border-radius:6px;width:30px;height:30px;cursor:pointer;font-size:14px;line-height:28px;text-align:center;';
                      b.onclick = () => { window.__chargegpt_close_req = true; };
                      if (document.body) document.body.appendChild(b);
                    })();
                    """
                )
                if window.evaluate_js("Boolean(window.__chargegpt_close_req)"):
                    done.set()
                    window.destroy()
                    return

                if "chatgpt.com" in current_url and "auth.openai.com" not in current_url and "/auth/" not in current_url:
                    # 1. Force dark theme on chatgpt.com and auto-click 'Log in' once so NextAuth mints a valid PKCE state
                    if not clicked_login:
                        clicked = window.evaluate_js(
                            """
                            (() => {
                              try {
                                localStorage.setItem('theme', 'dark');
                                document.documentElement.classList.add('dark');
                                document.documentElement.style.colorScheme = 'dark';
                              } catch (e) {}
                              const btn = document.querySelector('[data-testid="login-button"]')
                                || Array.from(document.querySelectorAll('button, a')).find(
                                     el => /^log\\s*in$/i.test((el.innerText || '').trim())
                                   );
                              if (btn) { btn.click(); return true; }
                              return false;
                            })();
                            """
                        )
                        if clicked:
                            clicked_login = True
                            time.sleep(2.0)
                            continue

                    # 2. Only poll /api/auth/session once the NextAuth session cookie is present
                    cmap = _extract_cookie_dict(window)
                    has_sess = any("next-auth.session-token" in k for k in cmap)
                    if has_sess:
                        window.evaluate_js(
                            """
                            (() => {
                              if (window.__usage_auth_pending) return;
                              window.__usage_auth_pending = true;
                              fetch('/api/auth/session', { credentials: 'include', cache: 'no-store' })
                                .then(r => (r.ok ? r.json() : null))
                                .then(d => { if (d && d.accessToken) window.__usage_auth = d; })
                                .catch(() => {})
                                .finally(() => { window.__usage_auth_pending = false; });
                            })();
                            """
                        )
                        auth_data = window.evaluate_js("window.__usage_auth || null")
                        if isinstance(auth_data, dict) and auth_data.get("accessToken"):
                            cookie_header = "; ".join(f"{k}={v}" for k, v in cmap.items())
                            headers: dict[str, str] = {
                                "accept": "*/*",
                                "accept-language": "en-US,en;q=0.9",
                                "authorization": f"Bearer {auth_data['accessToken']}",
                                "referer": "https://chatgpt.com/",
                                "user-agent": DEFAULT_USER_AGENT,
                            }
                            acct = auth_data.get("account")
                            if isinstance(acct, dict) and acct.get("id"):
                                headers["chatgpt-account-id"] = acct["id"]
                            result["config"] = {
                                "url": CHATGPT_USAGE_URL,
                                "headers": headers,
                                "cookie": cookie_header,
                            }
                            done.set()
                            window.destroy()
                            return
            except Exception:
                pass
            time.sleep(1.5)
        if not done.is_set():
            done.set()
            try:
                window.destroy()
            except Exception:
                pass

    bg = _configure_webview_theme(force_dark=True)
    window = webview.create_window(
        "Sign in to ChatGPT (In-Memory Session)",
        "https://chatgpt.com/auth/login?next=%2F",
        background_color=bg,
        **_centered_desktop_window_box(),
    )
    window.events.closed += lambda: done.set()
    webview.start(_poll, window, gui="edgechromium" if sys.platform == "win32" else None, private_mode=True)

    if "config" not in result:
        raise RuntimeError("ChatGPT login window closed or timed out before capturing session.")
    return result["config"]


def login_claude_ephemeral(timeout_seconds: int = 300) -> dict[str, Any]:
    """Open a private WebView2 window to claude.ai, detect sign-in via /api/organizations, and fetch live usage."""
    try:
        import webview
    except ImportError as exc:
        raise RuntimeError("Ephemeral login requires 'pywebview' (`pip install pywebview`).") from exc

    result: dict[str, Any] = {}
    done = threading.Event()

    def _poll(window: Any) -> None:
        _center_window_win32(window.title)
        deadline = time.monotonic() + timeout_seconds
        while not done.is_set() and time.monotonic() < deadline:
            try:
                current_url = window.get_current_url() or ""
                window.evaluate_js(
                    """
                    (() => {
                      if (window.__chargegpt_esc_bound) return;
                      window.__chargegpt_esc_bound = true;
                      window.addEventListener('keydown', e => {
                        if (e.key === 'Escape') window.__chargegpt_close_req = true;
                      });
                      const b = document.createElement('button');
                      b.textContent = '✕';
                      b.title = 'Close (Esc)';
                      b.style.cssText = 'position:fixed;top:12px;right:16px;z-index:2147483647;background:rgba(40,40,45,0.75);color:#ececec;border:1px solid #555;border-radius:6px;width:30px;height:30px;cursor:pointer;font-size:14px;line-height:28px;text-align:center;';
                      b.onclick = () => { window.__chargegpt_close_req = true; };
                      if (document.body) document.body.appendChild(b);
                    })();
                    """
                )
                if window.evaluate_js("Boolean(window.__chargegpt_close_req)"):
                    done.set()
                    window.destroy()
                    return

                # Only poll once user is past the login/magic-link screen
                if "claude.ai" in current_url and "/login" not in current_url and "/magic-link" not in current_url:
                    window.evaluate_js(
                        """
                        (() => {
                          if (window.__claude_probe_pending || window.__claude_ready) return;
                          window.__claude_probe_pending = true;
                          fetch('/api/organizations', { credentials: 'include', cache: 'no-store' })
                            .then(r => (r.ok ? r.json() : null))
                            .then(async orgs => {
                              if (!Array.isArray(orgs) || !orgs.length) return;
                              const org = orgs.find(o => o && o.uuid) || orgs[0];
                              if (!org || !org.uuid) return;
                              const freePlan = org.billing_type === 'none' ||
                                org.rate_limit_tier === 'default_claude_ai';
                              window.__claude_ready = {
                                org_id: org.uuid,
                                plan: freePlan ? 'Free' :
                                  (org.rate_limit_tier || org.billing_type || null)
                              };
                            })
                            .catch(() => {})
                            .finally(() => { window.__claude_probe_pending = false; });
                        })();
                        """
                    )
                    ready = window.evaluate_js("window.__claude_ready || null")
                    if isinstance(ready, dict) and ready.get("org_id"):
                        org_id = ready["org_id"]
                        cmap = _extract_cookie_dict(window)
                        cookie_header = "; ".join(f"{k}={v}" for k, v in cmap.items())
                        result["config"] = {
                            "url": f"https://claude.ai/api/organizations/{org_id}/usage",
                            "org_id": org_id,
                            "plan": ready.get("plan"),
                            "headers": {
                                "accept": "*/*",
                                "accept-language": "en-US,en;q=0.9",
                                "referer": "https://claude.ai/settings/usage",
                                "user-agent": DEFAULT_USER_AGENT,
                            },
                            "cookie": cookie_header,
                        }
                        done.set()
                        window.destroy()
                        return
            except Exception:
                pass
            time.sleep(1.5)
        if not done.is_set():
            done.set()
            try:
                window.destroy()
            except Exception:
                pass

    bg = _configure_webview_theme(force_dark=False)
    window = webview.create_window(
        "Sign in to Claude (In-Memory Session)",
        "https://claude.ai/",
        background_color=bg,
        **_centered_desktop_window_box(),
    )
    window.events.closed += lambda: done.set()
    webview.start(_poll, window, gui="edgechromium" if sys.platform == "win32" else None, private_mode=True)

    if "config" not in result:
        raise RuntimeError("Claude login window closed or timed out before capturing session.")
    return result["config"]




GEMINI_USAGE_SCRIPT = r"""
(() => {
  const text = document.body?.innerText || '';
  const current = text.match(/Current\s+usage[\s\S]{0,120}?(\d{1,3})\s*%\s*used/i);
  const weekly = text.match(/Weekly\s+limit[\s\S]{0,120}?(\d{1,3})\s*%\s*used/i);
  if (current && weekly) {
    const plan = text.match(/Usage\s+limits\s+(PRO|ULTRA|PLUS|FREE)\b/i);
    return {
      current_used: Number(current[1]),
      weekly_used: Number(weekly[1]),
      plan: plan ? plan[1] : null
    };
  }

  const controls = [...document.querySelectorAll(
    'a, button, [role="button"], [role="menuitem"], [aria-label], [data-test-id]'
  )].filter(el => el.getClientRects().length &&
    !el.closest('[hidden], [aria-hidden="true"], [inert]') &&
    !el.matches(':disabled, [aria-disabled="true"]'));
  const find = pattern => controls.find(el =>
    [el.getAttribute('aria-label'), el.getAttribute('title'),
     el.getAttribute('data-test-id'), el.innerText]
      .some(label => pattern.test((label || '').trim()))
  );
  const signedIn = Boolean(find(/^(?:google account(?::|$)|manage your google account|account-switcher)/i));
  const usage = find(/^usage[\s_-]+limits(?:[\s_-]+(?:button|menu[\s_-]*item))?$/i);
  const settings = find(/^settings(?:\s*(?:&|and)\s*help|[-_ ](?:button|menu))?$/i);
  const menu = find(/^(?:(?:open|show|expand|toggle)\s+(?:(?:the|main)\s+)?)?(?:menu|side\s*(?:bar|panel)|navigation menu)$|^side[-_]nav[-_]menu[-_]button$/i);
  const onUsagePage = [...document.querySelectorAll('h1, h2, [role="heading"]')]
    .some(heading => heading.getClientRects().length &&
      /^usage\s+limits$/i.test((heading.innerText || '').trim()));

  let action;
  if (!onUsagePage) {
    if (usage) {
      action = usage;
    } else if (settings && settings.getAttribute('aria-expanded') !== 'true') {
      action = settings;
    } else if (!settings && menu && menu.getAttribute('aria-expanded') !== 'true') {
      action = menu;
    }
  }
  const now = Date.now();
  if (action && (action !== window.__usageMonitorLastControl ||
      now - window.__usageMonitorLastClick > 900)) {
    window.__usageMonitorLastControl = action;
    window.__usageMonitorLastClick = now;
    action.click();
  }
  return {signed_in: signedIn || onUsagePage};
})()
"""


# Reuse the read-only quota query issued by the signed-in Usage Limits page.
# The URL is discovered anew each session because Google changes the query signature.
GEMINI_LIVE_SCRIPT = r"""
(() => {
  if (location.origin !== 'https://gemini.google.com') return {status: 401};
  const path = '/_/BardChatUi/graphql/schemas/GEMINI_WEB_GRAPHQL/executeQuery';
  if (!window.__trayGaugeQuotaRequest) {
    const requests = performance.getEntriesByType('resource').filter(({name}) => {
      const url = new URL(name);
      return url.origin === location.origin && url.pathname === path &&
        url.searchParams.has('query_signature') &&
        url.searchParams.get('variables')?.includes('GEMINI_USAGE_SETTINGS');
    });
    const request = requests[requests.length - 1];
    if (!request) return {status: -1};
    window.__trayGaugeQuotaRequest = request.name;
  }
  if (window.__trayGaugeQuotaResult) {
    const result = window.__trayGaugeQuotaResult;
    delete window.__trayGaugeQuotaResult;
    return result;
  }
  if (!window.__trayGaugeQuotaPending) {
    window.__trayGaugeQuotaPending = true;
    fetch(window.__trayGaugeQuotaRequest, {
      credentials: 'same-origin', cache: 'no-store', redirect: 'error',
      signal: AbortSignal.timeout(8000),
    }).then(async response => {
      if (!response.ok) {
        if ([400, 404, 410].includes(response.status)) {
          delete window.__trayGaugeQuotaRequest;
        }
        return {status: response.status};
      }
      const text = (await response.text()).replace(/^\)\]}'\s*/, '');
      const payload = JSON.parse(text);
      const info = [payload].flat().map(item => item?.data?.viewer?.rpcs?.getUsageInfo)
        .find(item => Array.isArray(item?.pools));
      const percent = type => {
        const used = info?.pools.find(pool => pool?.poolType === type)?.percentageUsed;
        return typeof used === 'number' && used >= 0 && used <= 1 ? 100 * used : null;
      };
      const current = percent('GXU_FIVE_HOURLY');
      const weekly = percent('GXU_WEEKLY');
      return {
        status: current === null && weekly === null ? 0 : 200,
        current_used: current,
        weekly_used: weekly,
        plan: info?.subscriptionTier ?? null,
      };
    }).catch(() => ({status: 0})).then(result => {
      window.__trayGaugeQuotaResult = result;
      window.__trayGaugeQuotaPending = false;
    });
  }
  return null;
})()
"""


def _read_gemini_usage_page(
    window: Any, stopped: threading.Event, timeout: float = 20,
) -> dict[str, Any] | None:
    """Reload Gemini and read its rendered Usage Limits page as a resilient fallback."""
    try:
        window.evaluate_js("location.reload()")
    except Exception:
        # A successful reload commonly interrupts the JavaScript invocation.
        pass
    stopped.wait(1)
    deadline = time.monotonic() + timeout
    while not stopped.is_set() and time.monotonic() < deadline:
        try:
            usage = window.evaluate_js(GEMINI_USAGE_SCRIPT)
            if isinstance(usage, dict) and all(
                type(usage.get(key)) is int and 0 <= usage[key] <= 100
                for key in ("current_used", "weekly_used")
            ):
                return usage
        except Exception:
            # Reloads and SPA navigation can briefly invalidate a WebView call.
            pass
        stopped.wait(0.25)
    return None


def _watch_gemini_usage(
    window: Any, emit: Callable[[dict[str, Any]], None], stopped: threading.Event,
    snapshot: dict[str, Any], interval: int,
) -> None:
    missing_since: float | None = None
    while not stopped.is_set():
        started = time.monotonic()
        result = None
        try:
            while not stopped.is_set() and time.monotonic() < started + 10:
                result = window.evaluate_js(GEMINI_LIVE_SCRIPT)
                if isinstance(result, dict):
                    break
                stopped.wait(0.25)
        except Exception:
            pass
        if stopped.is_set():
            return
        status = result.get("status") if isinstance(result, dict) else 0
        used_page_fallback = False
        if status == 0 or status >= 500:
            page_usage = _read_gemini_usage_page(window, stopped)
            if page_usage is not None:
                result = page_usage
                status = 200
                used_page_fallback = True
        if status == 200:
            missing_since = None
            update = {key: result.get(key) for key in ("current_used", "weekly_used", "plan")}
            update["plan"] = snapshot.get("plan") or update["plan"]
            update["live"] = True
            update["captured_at"] = datetime.now(timezone.utc).isoformat()
            emit(update)
            # Reloading the full page is deliberately less frequent than the
            # lightweight query so Google is not hammered when its API changes.
            refresh_interval = max(interval, 60) if used_page_fallback else interval
            stopped.wait(max(0, started + refresh_interval - time.monotonic()))
        elif status == -1:
            # The usage page may render its percentages before the matching
            # GraphQL resource appears in the performance timeline.
            missing_since = missing_since or time.monotonic()
            if time.monotonic() - missing_since >= 30:
                emit({"error": "Waiting for live Gemini usage request"})
            stopped.wait(2)
        elif status == 429:
            emit({"error": "Rate limited"})
            stopped.wait(60)
        elif status == 0 or status >= 500:
            emit({"error": "Refresh failed"})
            stopped.wait(30)
        else:
            emit({"error": "Reconnect Gemini" if status in (401, 403) else "Live Gemini usage unavailable"})
            # Do not tear down the private browser. Cookies can refresh and a
            # stale GraphQL request can be rediscovered on a later pass.
            stopped.wait(60 if status in (401, 403) else 30)


def login_gemini_ephemeral(
    timeout_seconds: int = 300,
    *,
    emit: Callable[[dict[str, Any]], None] | None = None,
    stopped: threading.Event | None = None,
    interval: int = 2,
) -> dict[str, Any]:
    """Read the Gemini usage page and optionally refresh in the private window."""
    try:
        import webview
    except ImportError as exc:
        raise RuntimeError("Gemini sign-in requires 'pywebview' (`pip install pywebview`).") from exc

    result: dict[str, Any] = {}
    closed = stopped if stopped is not None else threading.Event()

    def poll(window: Any) -> None:
        _center_window_win32(window.title)
        deadline = time.monotonic() + timeout_seconds
        signed_in_at = None
        while not closed.is_set() and time.monotonic() < deadline:
            try:
                url = urlsplit(window.get_current_url() or "")
                if url.scheme == "https" and url.hostname == "gemini.google.com":
                    usage = window.evaluate_js(GEMINI_USAGE_SCRIPT)
                    if isinstance(usage, dict) and all(
                        type(usage.get(key)) is int and 0 <= usage[key] <= 100
                        for key in ("current_used", "weekly_used")
                    ):
                        result.update(usage)
                        result["captured_at"] = datetime.now(timezone.utc).isoformat()
                        break
                    if isinstance(usage, dict) and usage.get("signed_in") and signed_in_at is None:
                        signed_in_at = time.monotonic()
                        deadline = min(deadline, signed_in_at + 45)
            except Exception:
                # Navigation can interrupt a WebView call while Google redirects.
                pass
            closed.wait(0.25)
        if not result and signed_in_at is not None:
            result.update(
                current_used=None, weekly_used=None, plan=None,
                message="Signed in to Gemini, but usage percentages were unavailable.",
            )
        try:
            if result and emit is not None and not closed.is_set():
                emit(result)
                if not result.get("message"):
                    window.hide()
                    _watch_gemini_usage(window, emit, closed, result, interval)
        finally:
            try:
                window.destroy()
            except Exception:
                pass

    window = webview.create_window(
        "Gemini Usage Monitor | Settings > Usage limits",
        "https://gemini.google.com/signin",
        background_color=_configure_webview_theme(force_dark=False),
        **_centered_desktop_window_box(width=1120, height=760),
    )
    window.events.closed += closed.set
    webview.start(poll, window, gui="edgechromium" if sys.platform == "win32" else None, private_mode=True)

    if not result:
        raise RuntimeError(
            "No Gemini usage was captured. After signing in, open Settings > Usage limits "
            "and leave the page open until both percentages appear."
        )
    return result


class MultiAIUsageClient:
    """Fetch live ChatGPT and Claude usage and report captured Gemini usage."""

    SUPPORTED_PROVIDERS = ("chatgpt", "claude", "gemini")

    def __init__(self, config_path: Path | None = DEFAULT_CONFIG_PATH) -> None:
        self.config_path = Path(config_path) if config_path is not None else None
        self.providers: dict[str, dict[str, Any]] = {}
        self.ephemeral_providers: set[str] = set()
        if self.config_path is not None and self.config_path.exists():
            self._load_file(self.config_path)

    def _load_file(self, path: Path) -> None:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if "providers" in raw and isinstance(raw["providers"], dict):
            for name, cfg in raw["providers"].items():
                if name in self.SUPPORTED_PROVIDERS and isinstance(cfg, dict):
                    self.providers[name] = cfg
        elif "url" in raw or "headers" in raw:
            # Backward compatibility with flat ChatGPT usage_config.json
            self.providers["chatgpt"] = raw

    def set_provider_memory(self, provider: str, config: dict[str, Any]) -> None:
        self.providers[provider] = config
        self.ephemeral_providers.add(provider)

    def save_provider_file(self, provider: str, config: dict[str, Any]) -> None:
        if self.config_path is None:
            raise RuntimeError("No config_path configured.")
        self.providers[provider] = config
        self.ephemeral_providers.discard(provider)
        disk_data: dict[str, Any] = {"providers": {}}
        if self.config_path.exists():
            existing = json.loads(self.config_path.read_text(encoding="utf-8"))
            if "providers" in existing and isinstance(existing["providers"], dict):
                disk_data["providers"] = existing["providers"]
            elif "url" in existing or "headers" in existing:
                disk_data["providers"]["chatgpt"] = existing
        disk_data["providers"][provider] = config
        self.config_path.write_text(json.dumps(disk_data, indent=2) + "\n", encoding="utf-8")

    def clear_all(self) -> None:
        self.providers.clear()
        self.ephemeral_providers.clear()

    def configured_providers(self) -> list[str]:
        return [p for p in self.SUPPORTED_PROVIDERS if p in self.providers]

    def fetch_provider(self, provider: str, backend: str = "auto") -> dict[str, Any]:
        if provider not in self.providers:
            raise RuntimeError(f"{provider} is not signed in or configured.")
        return self.fetch_session(provider, self.providers[provider], backend)

    def fetch_session(self, provider: str, cfg: dict[str, Any], backend: str = "auto") -> dict[str, Any]:
        if provider == "gemini":
            return {
                "provider": "gemini",
                "plan": cfg.get("plan"),
                "account": None,
                "windows": [
                    {"name": name, "slot": slot, "used_percent": cfg[field]}
                    for name, slot, field in (
                        ("Current Usage", "period", "current_used"), ("Weekly Limit", "weekly", "weekly_used")
                    )
                    if valid_usage_percent(cfg.get(field))
                ],
                "message": cfg.get("message"),
                "raw": cfg,
            }
        headers = dict(cfg.get("headers", {}))

        if provider == "chatgpt":
            url = cfg.get("url", CHATGPT_USAGE_URL)
            try:
                raw = _session_get_json(url, cfg, headers, backend)
            except UsageHTTPError as exc:
                if exc.status not in (401, 403) or url != CHATGPT_USAGE_URL or not _renew_chatgpt_session(cfg):
                    raise
                raw = _session_get_json(url, cfg, cfg["headers"], backend)
            return self._normalize_chatgpt(raw, cfg)

        if provider == "claude":
            url = cfg.get("url")
            if not url:
                org_id = cfg.get("org_id")
                if not org_id:
                    orgs = _session_get_json(CLAUDE_ORGS_URL, cfg, headers, backend)
                    if isinstance(orgs, list) and orgs and isinstance(orgs[0], dict):
                        org_id = orgs[0].get("uuid")
                if not org_id:
                    raise RuntimeError("Could not determine Claude organization UUID.")
                url = f"https://claude.ai/api/organizations/{org_id}/usage"
                cfg["org_id"] = org_id
                cfg["url"] = url
            raw = _session_get_json(url, cfg, headers, backend)
            norm = self._normalize_claude(raw)
            if cfg.get("plan") and not norm.get("plan"):
                norm["plan"] = cfg["plan"]
            return norm

        raise ValueError(f"Unsupported provider: {provider}")

    def _normalize_chatgpt(self, raw: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise RuntimeError("ChatGPT usage response was unavailable.")
        claims = decode_jwt_claims(cfg.get("headers", {}).get("authorization", ""))
        auth_meta = claims.get("https://api.openai.com/auth", {})
        profile = claims.get("https://api.openai.com/profile", {})

        windows: list[dict[str, Any]] = []
        for section_key, prefix in (("rate_limit", "Session"), ("code_review_rate_limit", "Code Review")):
            sec = raw.get(section_key)
            if isinstance(sec, dict):
                for win_key, label in (("primary_window", "Primary"), ("secondary_window", "Weekly")):
                    win = sec.get(win_key)
                    if isinstance(win, dict) and valid_usage_percent(win.get("used_percent")):
                        windows.append({
                            "name": f"{prefix} {label}",
                            "slot": ("period" if win_key == "primary_window" else "weekly") if section_key == "rate_limit" else None,
                            "used_percent": win.get("used_percent"),
                            "resets_at": win.get("reset_at") or win.get("reset_after_seconds"),
                            "is_duration": "reset_after_seconds" in win and "reset_at" not in win,
                            "window_seconds": win.get("limit_window_seconds"),
                        })

        if not windows:
            raise RuntimeError("ChatGPT usage response contained no quota values.")
        return {
            "provider": "chatgpt",
            "plan": raw.get("plan_type") or auth_meta.get("chatgpt_plan_type"),
            "account": raw.get("email") or profile.get("email"),
            "windows": windows,
            "raw": raw,
        }

    def _normalize_claude(self, raw: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise RuntimeError("Claude usage response was unavailable.")
        windows: list[dict[str, Any]] = []
        mapping = (
            ("five_hour", "5-Hour Session", "period"),
            ("seven_day", "7-Day Weekly", "weekly"),
            ("seven_day_sonnet", "7-Day Sonnet", None),
            ("seven_day_opus", "7-Day Opus", None),
        )
        for key, label, slot in mapping:
            win = raw.get(key)
            if isinstance(win, dict) and valid_usage_percent(win.get("utilization")):
                windows.append({
                    "name": label,
                    "slot": slot,
                    "used_percent": win.get("utilization"),
                    "resets_at": win.get("resets_at"),
                    "is_duration": False,
                    "window_seconds": None,
                })
        if not windows and raw.get("member_dashboard_available") is False:
            return {
                "provider": "claude",
                "plan": "Free",
                "account": None,
                "windows": [],
                "message": "Usage limits unavailable for this Claude plan",
                "raw": raw,
            }
        if not windows:
            raise RuntimeError("Claude usage response contained no quota values.")
        return {
            "provider": "claude",
            "plan": None,
            "account": None,
            "windows": windows,
            "raw": raw,
        }

    def fetch_all(self, providers: list[str] | None = None, backend: str = "auto") -> dict[str, Any]:
        targets = providers or self.configured_providers()
        results: dict[str, Any] = {}
        for p in targets:
            try:
                results[p] = self.fetch_provider(p, backend=backend)
            except Exception as exc:
                results[p] = {"provider": p, "error": str(exc)}
        return results


def format_summary(results: dict[str, Any]) -> str:
    """Format normalized multi-provider results into a readable summary."""
    if not results:
        return "No providers configured or signed in. Run with --login chatgpt or --login claude."
    lines: list[str] = []
    for provider, info in results.items():
        title = provider.upper()
        if info.get("plan"):
            title += f" [{info['plan']}]"
        if info.get("account"):
            title += f" ({info['account']})"
        lines.append(title)
        lines.append("-" * len(title))

        if "error" in info:
            lines.append(f"  Error: {info['error']}")
            lines.append("")
            continue

        windows = info.get("windows") or []
        if info.get("message"):
            lines.append(f"  {info['message']}")
        elif not windows:
            lines.append("  Raw: " + json.dumps(info.get("raw", {}))[:300])
        else:
            for w in windows:
                used = w.get("used_percent")
                left = (100 - used) if isinstance(used, (int, float)) else None
                reset_val = w.get("resets_at")
                reset_str = (
                    f"in {format_duration(reset_val)}"
                    if w.get("is_duration")
                    else format_timestamp(reset_val)
                )
                reset = f", resets {reset_str}" if provider != "gemini" else ""
                lines.append(f"  {w['name']}: {used}% used ({left}% left){reset}")
        captured_at = (info.get("raw") or {}).get("captured_at") if provider == "gemini" else None
        if captured_at:
            lines.append(f"  Snapshot captured at {captured_at}")
        lines.append("")
    return "\n".join(lines).rstrip()


def highest_usage_percent(results: dict[str, Any]) -> int | None:
    """Return the highest primary/session used_percent across active providers."""
    vals: list[float] = []
    for info in results.values():
        for w in info.get("windows") or []:
            if isinstance(w.get("used_percent"), (int, float)):
                vals.append(float(w["used_percent"]))
                break  # primary/first window per provider
    return int(round(max(vals))) if vals else None


def run_tray(client: MultiAIUsageClient, interval: int, backend: str) -> int:
    """Run as a Windows system-tray / taskbar notification icon."""
    try:
        import pystray
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        print(
            "Tray mode requires 'pystray' and 'pillow'. Install them with:\n"
            "  pip install pystray pillow",
            file=sys.stderr,
        )
        return 1

    def make_icon(pct: int | None, error: bool = False) -> Image.Image:
        size = 64
        if error:
            bg, text = (180, 40, 40), "!"
        elif pct is None:
            bg, text = (80, 90, 105), "?"
        elif pct >= 90:
            bg, text = (200, 50, 50), f"{pct}"
        elif pct >= 70:
            bg, text = (210, 140, 20), f"{pct}"
        else:
            bg, text = (25, 135, 84), f"{pct}"

        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle([2, 2, size - 2, size - 2], radius=14, fill=bg)
        font = ImageFont.load_default()
        bbox = draw.textbbox((0, 0), text, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.text(((size - tw) / 2, (size - th) / 2 - 2), text, fill=(255, 255, 255), font=font)
        return img

    state: dict[str, Any] = {"summary": "Initializing...", "stop": False}

    def refresh(icon: pystray.Icon) -> None:
        if not client.configured_providers():
            state["summary"] = "Not signed in. Use 'Sign In' from the tray menu."
            icon.icon = make_icon(None)
            icon.title = "AI Usage: Signed out"
            return
        results = client.fetch_all(backend=backend)
        state["summary"] = format_summary(results)
        pct = highest_usage_percent(results)
        has_err = any("error" in v for v in results.values())
        icon.icon = make_icon(pct, error=(has_err and pct is None))

        tooltip_parts = []
        for p, info in results.items():
            if info.get("windows"):
                tooltip_parts.append(f"{p.title()}: {info['windows'][0]['used_percent']}%")
            elif info.get("message"):
                tooltip_parts.append(f"{p.title()}: usage unavailable")
            elif "error" in info:
                tooltip_parts.append(f"{p.title()}: err")
        icon.title = " | ".join(tooltip_parts)[:120] or "AI Usage"

    def poll_loop(icon: pystray.Icon) -> None:
        while not state["stop"]:
            refresh(icon)
            for _ in range(max(5, interval)):
                if state["stop"]:
                    break
                time.sleep(1)

    def on_refresh(icon: pystray.Icon, _item: Any) -> None:
        threading.Thread(target=refresh, args=(icon,), daemon=True).start()

    sign_out_generation = 0

    def on_login_chatgpt(icon: pystray.Icon, _item: Any) -> None:
        generation = sign_out_generation

        def _worker() -> None:
            try:
                cfg = login_chatgpt_ephemeral()
                if state["stop"] or generation != sign_out_generation:
                    return
                client.set_provider_memory("chatgpt", cfg)
                refresh(icon)
            except Exception as exc:
                if not state["stop"] and generation == sign_out_generation:
                    state["summary"] = f"ChatGPT login error: {exc}"
        threading.Thread(target=_worker, daemon=True).start()

    def on_login_claude(icon: pystray.Icon, _item: Any) -> None:
        generation = sign_out_generation

        def _worker() -> None:
            try:
                cfg = login_claude_ephemeral()
                if state["stop"] or generation != sign_out_generation:
                    return
                client.set_provider_memory("claude", cfg)
                refresh(icon)
            except Exception as exc:
                if not state["stop"] and generation == sign_out_generation:
                    state["summary"] = f"Claude login error: {exc}"
        threading.Thread(target=_worker, daemon=True).start()

    gemini_login_lock = threading.Lock()

    def on_login_gemini(icon: pystray.Icon, _item: Any) -> None:
        if not gemini_login_lock.acquire(blocking=False):
            return
        generation = sign_out_generation

        def worker() -> None:
            try:
                # pywebview needs the main thread. Keep the tray running in this process.
                completed = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve()), "--no-config",
                     "--login", "gemini", "--provider", "gemini", "--json"],
                    capture_output=True, text=True, timeout=330,
                )
                if state["stop"] or generation != sign_out_generation:
                    return
                if completed.returncode:
                    raise RuntimeError(completed.stderr.strip() or "Gemini sign-in failed.")
                snapshot = json.loads(completed.stdout)["gemini"]["raw"]
                client.set_provider_memory("gemini", snapshot)
                refresh(icon)
            except Exception as exc:
                if not state["stop"] and generation == sign_out_generation:
                    state["summary"] = f"Gemini login error: {exc}"
                    icon.title = "Gemini sign-in failed. See Print Summary."
            finally:
                gemini_login_lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def on_sign_out(icon: pystray.Icon, _item: Any) -> None:
        nonlocal sign_out_generation
        sign_out_generation += 1
        client.clear_all()
        state["summary"] = "Signed out; all in-memory tokens cleared."
        icon.icon = make_icon(None)
        icon.title = "AI Usage: Signed out"

    def on_print_summary(_icon: pystray.Icon, _item: Any) -> None:
        print("\n" + state["summary"] + "\n", flush=True)

    def on_quit(icon: pystray.Icon, _item: Any) -> None:
        client.clear_all()
        state["stop"] = True
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem("Refresh Now", on_refresh),
        pystray.MenuItem("Sign In: ChatGPT (In-Memory)", on_login_chatgpt),
        pystray.MenuItem("Sign In: Claude (In-Memory)", on_login_claude),
        pystray.MenuItem("Sign In: Gemini (Usage Snapshot)", on_login_gemini),
        pystray.MenuItem("Print Summary to Console", on_print_summary),
        pystray.MenuItem("Open ChatGPT", lambda _i, _m: webbrowser.open("https://chatgpt.com/")),
        pystray.MenuItem("Open Claude", lambda _i, _m: webbrowser.open("https://claude.ai/")),
        pystray.MenuItem("Sign Out All (Clear Memory)", on_sign_out),
        pystray.MenuItem("Quit", on_quit),
    )
    icon = pystray.Icon("ai_usage", make_icon(None), "AI Usage Monitor", menu)
    threading.Thread(target=poll_loop, args=(icon,), daemon=True).start()
    icon.run()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Monitor ChatGPT, Claude, and Gemini usage limits (CLI + Windows tray)."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Optional JSON config file (default: {DEFAULT_CONFIG_PATH.name})",
    )
    parser.add_argument(
        "--provider",
        choices=("all", *MultiAIUsageClient.SUPPORTED_PROVIDERS),
        default="all",
        help="Provider(s) to query (default: all configured/logged-in).",
    )
    parser.add_argument(
        "--no-config",
        action="store_true",
        help="Ignore usage_config.json completely (use in-memory --login sessions only).",
    )
    parser.add_argument(
        "--login",
        nargs="+",
        choices=(*MultiAIUsageClient.SUPPORTED_PROVIDERS, "all"),
        metavar="PROVIDER",
        help="Sign in via private WebView2 (tokens kept in RAM only, never saved).",
    )
    parser.add_argument(
        "--import-curl",
        nargs="+",
        metavar=("PROVIDER", "FILE"),
        help="Import a DevTools cURL for 'chatgpt' or 'claude' (reads stdin if FILE omitted).",
    )
    parser.add_argument("--json", action="store_true", help="Print raw normalized JSON.")
    parser.add_argument(
        "--backend",
        choices=("auto", "urllib", "curl"),
        default="auto",
        help="HTTP backend (default: auto, falls back to curl on 403).",
    )
    parser.add_argument("--watch", type=int, metavar="SECONDS", help="Poll every N seconds.")
    parser.add_argument("--tray", action="store_true", help="Run as a Windows system tray icon.")
    parser.add_argument("--interval", type=int, default=300, help="Tray poll interval in seconds.")

    args = parser.parse_args(argv)
    client = MultiAIUsageClient(None if args.no_config else args.config)

    if args.import_curl:
        provider = args.import_curl[0].lower()
        if provider not in ("chatgpt", "claude"):
            print(f"Unsupported provider '{provider}'. Choose chatgpt or claude.", file=sys.stderr)
            return 2
        if len(args.import_curl) > 1:
            curl_text = Path(args.import_curl[1]).read_text(encoding="utf-8")
        else:
            print("Paste 'Copy as cURL' command, then Ctrl+Z+Enter (Windows) or Ctrl+D:")
            curl_text = sys.stdin.read()
        default_url = CHATGPT_USAGE_URL if provider == "chatgpt" else CLAUDE_ORGS_URL
        parsed = parse_curl_command(curl_text, default_url=default_url)
        client.save_provider_file(provider, parsed)
        print(f"Saved {provider} config to {args.config}")
        return 0

    if args.login:
        targets = (
            list(MultiAIUsageClient.SUPPORTED_PROVIDERS)
            if "all" in args.login
            else list(dict.fromkeys(args.login))
        )
        sign_in = {
            "chatgpt": login_chatgpt_ephemeral,
            "claude": login_claude_ephemeral,
            "gemini": login_gemini_ephemeral,
        }
        for p in targets:
            try:
                cfg = sign_in[p]()
                client.set_provider_memory(p, cfg)
            except Exception as exc:
                print(f"{p} login failed: {exc}", file=sys.stderr)
                return 1

    if args.tray:
        return run_tray(client, interval=args.interval, backend=args.backend)

    selected = (
        None if args.provider == "all" else [args.provider]
    )

    try:
        while True:
            results = client.fetch_all(providers=selected, backend=args.backend)
            if args.json:
                print(json.dumps(results, indent=2))
            else:
                print(format_summary(results))
            if not args.watch:
                has_err = any("error" in v for v in results.values())
                return 1 if (not results or has_err) else 0
            time.sleep(max(5, args.watch))
    finally:
        client.clear_all()


if __name__ == "__main__":
    raise SystemExit(main())
