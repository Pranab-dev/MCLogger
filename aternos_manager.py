from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import random
import re
import secrets
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

try:
    import cloudscraper
except ImportError:
    cloudscraper = None

log = logging.getLogger("mclogger.aternos")

_SESSION_FILE = Path(".aternos_session")
_BASE_URL = "https://aternos.org"

_BROWSER_NAV_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "max-age=0",
    "Sec-CH-UA": '"Chromium";v="134", "Not:A-Brand";v="24", "Google Chrome";v="134"',
    "Sec-CH-UA-Mobile": "?0",
    "Sec-CH-UA-Platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}

_BROWSER_XHR_HEADERS = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": _BASE_URL,
    "Sec-CH-UA": '"Chromium";v="134", "Not:A-Brand";v="24", "Google Chrome";v="134"',
    "Sec-CH-UA-Mobile": "?0",
    "Sec-CH-UA-Platform": '"Windows"',
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
    "X-Requested-With": "XMLHttpRequest",
}

_DIRECT_TOKEN_RE = re.compile(
    r'AJAX_TOKEN["\'\]]*\s*=\s*["\']([A-Za-z0-9_]{16,32})["\']'
)
_AJAX_STMT_RE = re.compile(
    r'window\[["\']AJAX_TOKEN["\']\]\s*=\s*([^;\n]+)',
    re.IGNORECASE,
)
_MAP_REVERSE_ARRAY_RE = re.compile(
    r'\[((?:\s*["\'][A-Za-z0-9_]+["\']\s*,?)+)\]\s*\.map\(\s*\w+\s*=>\s*\w+\.split\(["\']["\']\)\.reverse\(\)\.join\(["\']["\']\)\)'
)
_ARRAY_REVERSE_JOIN_RE = re.compile(
    r'\[((?:\s*["\'][A-Za-z0-9_]+["\']\s*,?)+)\]\s*\.reverse\(\)\.join\(["\']["\']\)'
)
_ARRAY_JOIN_RE = re.compile(
    r'\[((?:\s*["\'][A-Za-z0-9_]+["\']\s*,?)+)\]\s*\.join\(["\']["\']\)'
)
_STRING_LITERAL_RE = re.compile(r'["\']([A-Za-z0-9_]+)["\']')
_ATOB_RE = re.compile(r"atob\(['\"]([A-Za-z0-9+/=]+)['\"]\)")
_LAST_STATUS_RE = re.compile(r"var\s+lastStatus\s*=\s*(\{.*?\})\s*;", re.DOTALL)
_SERVER_ID_RE = re.compile(
    r'data-id=["\']([a-zA-Z0-9]{12,20})["\'][\s\S]{0,600}?server-name["\'][^>]*>\s*([^<\s]+)',
    re.IGNORECASE,
)
_ANY_SERVER_ID_RE = re.compile(r'data-id=["\']([a-zA-Z0-9]{12,20})["\']')
_BANNED_PLAYER_DIV_RE = re.compile(
    r'class=["\'][^"\']*list-name[^"\']*["\'][^>]*>([\s\S]*?)</div>',
    re.IGNORECASE,
)
_DATA_NAME_RE = re.compile(r'data-name=["\']([^"\']+)["\']', re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _human_pause(min_s: float = 0.65, max_s: float = 1.65) -> None:
    """Sleep for a natural human reaction/click delay in worker threads."""
    time.sleep(random.uniform(min_s, max_s))


class AternosManager:
    """
    Human-emulated Aternos supervisor for the Silly Development backend.
    Browses Aternos with full Chrome headers and natural reaction pauses:
    checks whether MCLogger is in-game; if offline/kicked, unbans MCLogger first
    (if banned) and then starts the Aternos server.
    """

    def __init__(self, config) -> None:
        self.config = config
        self._lock = asyncio.Lock()
        self._scraper: Any = None
        self._ajax_token: str | None = None
        self._server_id: str | None = None

        self.known_banned: bool = False
        self.supervisor_state: str = "🟡 Initializing..."
        self._cooldown_until: float = 0.0
        self._wake_event = asyncio.Event()

        self._cached_status_at: float = 0.0
        self._cached_is_online: bool = True
        self._cached_label: str = "unknown"
        self._cached_port: int | None = None

    def trigger_immediate_check(self) -> None:
        """Wake the supervisor loop immediately after a disconnect or ban."""
        self._wake_event.set()

    async def wait_for_next_cycle(self, min_s: float = 45.0, max_s: float = 85.0) -> None:
        """Sleep for a randomized human polling interval or until woken."""
        timeout = random.uniform(min_s, max_s)
        try:
            await asyncio.wait_for(self._wake_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
        finally:
            self._wake_event.clear()

    def is_configured(self) -> bool:
        return bool(self.config.aternos_session or _SESSION_FILE.is_file())

    def _extract_ajax_token(self, html: str) -> str | None:
        match = _DIRECT_TOKEN_RE.search(html)
        if match:
            return match.group(1)

        for stmt_match in _AJAX_STMT_RE.finditer(html):
            expr = stmt_match.group(1)

            for rev_match in _MAP_REVERSE_ARRAY_RE.finditer(expr):
                parts = _STRING_LITERAL_RE.findall(rev_match.group(1))
                candidate = "".join(p[::-1] for p in parts)
                if 16 <= len(candidate) <= 32:
                    return candidate

            for arr_rev in _ARRAY_REVERSE_JOIN_RE.finditer(expr):
                parts = _STRING_LITERAL_RE.findall(arr_rev.group(1))
                candidate = "".join(reversed(parts))
                if 16 <= len(candidate) <= 32:
                    return candidate

            for arr_join in _ARRAY_JOIN_RE.finditer(expr):
                parts = _STRING_LITERAL_RE.findall(arr_join.group(1))
                candidate = "".join(parts)
                if 16 <= len(candidate) <= 32:
                    return candidate

            ternary_str = re.search(r'\?\s*["\']([A-Za-z0-9_]{16,32})["\']', expr)
            if ternary_str:
                return ternary_str.group(1)

            node_bin = shutil.which("node") or shutil.which("nodejs")
            if node_bin:
                try:
                    js_code = (
                        "const window = globalThis; "
                        "window.document = {currentScript: {}}; "
                        "window.setTimeout = () => {}; "
                        "window.Map = Map; "
                        f"window['AJAX_TOKEN'] = {expr}; "
                        "if (typeof window['AJAX_TOKEN'] === 'string') "
                        "process.stdout.write(window['AJAX_TOKEN']);"
                    )
                    out = (
                        subprocess.check_output(
                            [node_bin, "-e", js_code],
                            timeout=3,
                            stderr=subprocess.DEVNULL,
                        )
                        .decode("utf-8", errors="ignore")
                        .strip()
                    )
                    if re.fullmatch(r"[A-Za-z0-9_]{16,32}", out):
                        return out
                except Exception:
                    pass

        for rev_match in _MAP_REVERSE_ARRAY_RE.finditer(html):
            parts = _STRING_LITERAL_RE.findall(rev_match.group(1))
            candidate = "".join(p[::-1] for p in parts)
            if 16 <= len(candidate) <= 32:
                return candidate

        decoded_parts: list[str] = []
        for b64_match in _ATOB_RE.finditer(html):
            try:
                decoded = base64.b64decode(b64_match.group(1)).decode(
                    "utf-8", errors="ignore"
                )
                decoded_parts.append(decoded)
                if re.fullmatch(r"[A-Za-z0-9_]{20}", decoded):
                    return decoded
            except Exception:
                continue

        combined = "".join(decoded_parts)
        token_match = re.search(r"[A-Za-z0-9_]{20}", combined)
        if token_match:
            return token_match.group(0)

        if self.config.aternos_token:
            return self.config.aternos_token

        return None

    def _is_cloudflare_blocked(self, resp: Any) -> bool:
        text_lower = (resp.text or "")[:2000].lower()
        return (
            resp.status_code in (403, 503)
            or "just a moment..." in text_lower
            or "cf-browser-verification" in text_lower
            or "challenge-platform" in text_lower
        )

    def _browser_get(self, scraper: Any, url: str, referer: str | None = None) -> Any:
        headers = dict(_BROWSER_NAV_HEADERS)
        if referer:
            headers["Referer"] = referer
        return scraper.get(url, headers=headers, timeout=15)

    def _make_sec(self, scraper: Any) -> str:
        key = secrets.token_hex(8)
        val = secrets.token_hex(8)
        scraper.cookies.set(f"ATERNOS_SEC_{key}", val, domain="aternos.org")
        return f"{key}:{val}"

    def _ajax_request(
        self,
        scraper: Any,
        path: str,
        method: str = "GET",
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        referer: str = f"{_BASE_URL}/server/",
    ) -> Any:
        if not self._ajax_token:
            resp = self._browser_get(scraper, f"{_BASE_URL}/server/", referer=f"{_BASE_URL}/servers/")
            self._ajax_token = self._extract_ajax_token(resp.text)
            if not self._ajax_token:
                raise RuntimeError(
                    "Could not extract Aternos AJAX_TOKEN from /server/."
                )

        sec = self._make_sec(scraper)
        query = dict(params or {})
        query["SEC"] = sec
        query["TOKEN"] = self._ajax_token

        headers = dict(_BROWSER_XHR_HEADERS)
        headers["Referer"] = referer

        url = f"{_BASE_URL}{path}"
        if method.upper() == "POST":
            return scraper.post(
                url, params=query, data=data, headers=headers, timeout=15
            )
        return scraper.get(url, params=query, headers=headers, timeout=15)

    def _ensure_logged_in_sync(self, force_refresh: bool = False) -> Any:
        if cloudscraper is None:
            raise RuntimeError("cloudscraper is not installed.")

        if (
            not force_refresh
            and self._scraper is not None
            and self._server_id
            and self._ajax_token
        ):
            return self._scraper

        if self._scraper is None or force_refresh:
            self._scraper = cloudscraper.create_scraper(
                browser={"browser": "chrome", "platform": "windows", "mobile": False}
            )
            self._scraper.cookies.set("ATERNOS_LANGUAGE", "en", domain="aternos.org")

        scraper = self._scraper
        self._ajax_token = None

        session_cookie = ""
        saved_token = ""
        if not force_refresh and _SESSION_FILE.is_file():
            try:
                saved = json.loads(_SESSION_FILE.read_text(encoding="utf-8"))
                session_cookie = saved.get("ATERNOS_SESSION", "")
                self._server_id = saved.get("ATERNOS_SERVER") or None
                saved_token = saved.get("AJAX_TOKEN", "")
            except Exception:
                session_cookie = _SESSION_FILE.read_text(encoding="utf-8").strip()

        if not session_cookie and self.config.aternos_session:
            session_cookie = self.config.aternos_session

        env_server_id = os.getenv("ATERNOS_SERVER", "").strip()
        if env_server_id and not self._server_id:
            self._server_id = env_server_id

        if not session_cookie:
            raise RuntimeError("ATERNOS_SESSION is not set in .env.")

        scraper.cookies.set("ATERNOS_SESSION", session_cookie, domain="aternos.org")
        if self._server_id:
            scraper.cookies.set("ATERNOS_SERVER", self._server_id, domain="aternos.org")

        servers_resp = self._browser_get(scraper, f"{_BASE_URL}/servers/", referer=f"{_BASE_URL}/go/")
        if self._is_cloudflare_blocked(servers_resp):
            raise RuntimeError("Cloudflare 503 blocked aternos.org")

        if "/go/" in servers_resp.url or "login" in servers_resp.url.lower():
            if _SESSION_FILE.is_file():
                try:
                    _SESSION_FILE.unlink()
                except Exception:
                    pass
            raise RuntimeError("ATERNOS_SESSION cookie is expired or invalid.")

        target_sub = self.config.aternos_subdomain.casefold()
        chosen_id = self._server_id
        for srv_id, srv_name in _SERVER_ID_RE.findall(servers_resp.text):
            if srv_name.strip().casefold() == target_sub:
                chosen_id = srv_id
                break

        if not chosen_id:
            all_ids = _ANY_SERVER_ID_RE.findall(servers_resp.text)
            if all_ids:
                chosen_id = all_ids[0]

        if not chosen_id:
            raise RuntimeError("Could not locate any server on this Aternos account.")

        _human_pause(0.55, 1.25)

        self._server_id = chosen_id
        scraper.cookies.set("ATERNOS_SERVER", chosen_id, domain="aternos.org")

        server_page = self._browser_get(
            scraper,
            f"{_BASE_URL}/server/",
            referer=f"{_BASE_URL}/servers/",
        )
        self._ajax_token = (
            self._extract_ajax_token(server_page.text)
            or self._extract_ajax_token(servers_resp.text)
            or saved_token
            or self.config.aternos_token
        )

        current_session = scraper.cookies.get("ATERNOS_SESSION") or session_cookie
        if current_session:
            try:
                _SESSION_FILE.write_text(
                    json.dumps(
                        {
                            "ATERNOS_SESSION": current_session,
                            "ATERNOS_SERVER": self._server_id,
                            "AJAX_TOKEN": self._ajax_token or "",
                        }
                    ),
                    encoding="utf-8",
                )
            except Exception:
                pass

        return scraper

    def _fetch_server_status_sync(self, scraper: Any) -> dict[str, Any]:
        resp = self._browser_get(
            scraper,
            f"{_BASE_URL}/server/",
            referer=f"{_BASE_URL}/servers/",
        )
        if self._is_cloudflare_blocked(resp):
            raise RuntimeError("Cloudflare 503 blocked /server/")

        token = self._extract_ajax_token(resp.text)
        if token:
            self._ajax_token = token

        match = _LAST_STATUS_RE.search(resp.text)
        if not match:
            raise RuntimeError("Could not read server status from Aternos page.")
        info = json.loads(match.group(1))

        label = str(info.get("label") or info.get("class") or "unknown").lower()
        status_num = info.get("status")
        raw_port = info.get("port")
        actual_port = (
            int(raw_port)
            if isinstance(raw_port, (int, str)) and str(raw_port).isdigit()
            else None
        )
        is_online = status_num in (1, 2, 3, 10) or label in (
            "online",
            "starting",
            "loading",
            "preparing",
        )

        self._cached_status_at = time.monotonic()
        self._cached_is_online = is_online
        self._cached_label = label
        self._cached_port = actual_port
        return info

    def _fetch_banned_players_sync(self, scraper: Any) -> list[str]:
        _human_pause(0.5, 1.1)
        resp = self._browser_get(
            scraper,
            f"{_BASE_URL}/players/banned-players",
            referer=f"{_BASE_URL}/players/",
        )
        if self._is_cloudflare_blocked(resp):
            raise RuntimeError("Cloudflare 503 blocked /players/banned-players")

        names: list[str] = []
        for raw_inner in _BANNED_PLAYER_DIV_RE.findall(resp.text):
            cleaned = _HTML_TAG_RE.sub("", raw_inner).strip()
            if cleaned:
                names.append(cleaned)
        for data_name in _DATA_NAME_RE.findall(resp.text):
            cleaned = data_name.strip()
            if cleaned and cleaned not in names:
                names.append(cleaned)
        return names

    def _run_supervisor_sync(self) -> list[str]:
        """
        Execute one human-paced supervisor check:
        1. Open /servers/ and /server/ like a real browser session.
        2. Check /players/banned-players and unban MCLogger FIRST if banned.
        3. Return to /server/ and send the start signal if offline.
        """
        actions: list[str] = []
        target_username = self.config.mc_username.strip()

        try:
            scraper = self._ensure_logged_in_sync(force_refresh=False)
            info = self._fetch_server_status_sync(scraper)
        except Exception:
            self._scraper = None
            scraper = self._ensure_logged_in_sync(force_refresh=True)
            info = self._fetch_server_status_sync(scraper)

        label = str(info.get("label") or info.get("class") or "unknown").lower()
        status_num = info.get("status")

        # Step 1: Visit banned-players page and unban MCLogger first if banned
        banned_players = self._fetch_banned_players_sync(scraper)
        matched_entry = next(
            (entry for entry in banned_players if entry.casefold() == target_username.casefold()),
            None,
        )
        is_banned = self.known_banned or (matched_entry is not None)
        self.known_banned = is_banned

        if is_banned:
            _human_pause(0.75, 1.65)
            name_to_remove = matched_entry or target_username
            resp = self._ajax_request(
                scraper,
                "/panel/ajax/players/remove.php",
                method="POST",
                data={"list": "ban", "name": name_to_remove},
                referer=f"{_BASE_URL}/players/banned-players",
            )
            if self._is_cloudflare_blocked(resp) or resp.status_code >= 400:
                raise RuntimeError(
                    f"Cloudflare/HTTP {resp.status_code} blocked auto-unban for {name_to_remove}"
                )
            self.known_banned = False
            actions.append(
                f"🔓 **Auto-Supervisor:** Unbanned **{name_to_remove}** on Aternos (server was **{label}**)."
            )

        # Step 2: Navigate back to /server/ and start if offline
        is_active = status_num in (1, 2, 3, 10) or label in (
            "online",
            "starting",
            "loading",
            "preparing",
            "queue",
        )
        if not is_active:
            _human_pause(0.8, 1.8)
            info = self._fetch_server_status_sync(scraper)
            label = str(info.get("label") or info.get("class") or "unknown").lower()
            status_num = info.get("status")

            if status_num not in (1, 2, 3, 10) and label not in (
                "online",
                "starting",
                "loading",
                "preparing",
                "queue",
            ):
                _human_pause(0.6, 1.4)
                resp = self._ajax_request(
                    scraper,
                    "/panel/ajax/start.php",
                    method="GET",
                    params={"headstart": 0, "access-credits": 0},
                    referer=f"{_BASE_URL}/server/",
                )
                if self._is_cloudflare_blocked(resp) or resp.status_code >= 400:
                    raise RuntimeError(
                        f"Cloudflare/HTTP {resp.status_code} blocked auto-start for {self.config.mc_host}"
                    )
                data = resp.json() if resp.text.strip().startswith("{") else {}

                if data.get("error") == "eula":
                    _human_pause(0.7, 1.3)
                    self._ajax_request(
                        scraper,
                        "/panel/ajax/eula.php",
                        method="GET",
                        referer=f"{_BASE_URL}/server/",
                    )
                    _human_pause(0.5, 1.0)
                    resp = self._ajax_request(
                        scraper,
                        "/panel/ajax/start.php",
                        method="GET",
                        params={"headstart": 0, "access-credits": 0},
                        referer=f"{_BASE_URL}/server/",
                    )
                    data = resp.json() if resp.text.strip().startswith("{") else {}

                if data.get("error"):
                    self.supervisor_state = f"⚠️ Aternos refused start: `{data.get('error')}`"
                else:
                    self.supervisor_state = f"🚀 Start signal sent to `{self.config.mc_host}`"
                    actions.append(
                        f"🚀 **Auto-Supervisor:** Detected **{self.config.mc_host}** was **{label}** and sent start signal."
                    )
        else:
            self.supervisor_state = f"🟢 Active (server is **{label}**, waiting for MCLogger join)"

        return actions

    async def run_supervisor_step(self, is_in_game: bool) -> list[str]:
        """
        Called periodically by the backend loop.
        If MCLogger is already in-game, stays idle.
        Otherwise unbans MCLogger (if banned) and starts the server (if offline).
        """
        if is_in_game:
            self.known_banned = False
            self.supervisor_state = "🟢 Idle (MCLogger is in-game)"
            return []

        if not self.is_configured():
            self.supervisor_state = "⚠️ Disabled (`ATERNOS_SESSION` not set in `.env`)"
            return []

        now = time.monotonic()
        if now < self._cooldown_until:
            remaining = int(self._cooldown_until - now)
            self.supervisor_state = (
                f"⏳ Cloudflare 503 cooldown ({remaining}s left — datacenter IP blocked)"
            )
            return []

        async with self._lock:
            try:
                return await asyncio.to_thread(self._run_supervisor_sync)
            except Exception as exc:
                err_str = str(exc)
                if "503" in err_str or "403" in err_str or "cloudflare" in err_str.lower():
                    self._cooldown_until = time.monotonic() + random.uniform(270.0, 360.0)
                    self.supervisor_state = (
                        "⚠️ Blocked by Cloudflare 503 on Aternos AJAX (retrying in ~5m)"
                    )
                    log.warning("Auto-supervisor hit Cloudflare block (%s); cooling down.", err_str)
                else:
                    self.supervisor_state = f"⚠️ Supervisor check failed: `{err_str}`"
                    log.warning("Auto-supervisor check failed: %s", err_str)
                return []

    async def is_our_server_online(self) -> tuple[bool, str, int | None]:
        """Verify whether OUR configured Aternos server is genuinely online right now."""
        if not self.is_configured():
            return True, "unverified", None

        if time.monotonic() - self._cached_status_at < 20.0:
            return self._cached_is_online, self._cached_label, self._cached_port

        async with self._lock:
            def _op() -> tuple[bool, str, int | None]:
                scraper = self._ensure_logged_in_sync(force_refresh=False)
                self._fetch_server_status_sync(scraper)
                return self._cached_is_online, self._cached_label, self._cached_port

            try:
                return await asyncio.to_thread(_op)
            except Exception as exc:
                log.debug("Could not verify Aternos server status: %s", exc)
                return True, "api_error", None

    async def get_status_report(self) -> tuple[str, str, str]:
        """Return (aternos_server_line, ban_status_line, supervisor_line) for /status."""
        target_username = self.config.mc_username.strip()

        if not self.is_configured():
            ban_str = (
                f"🔴 **BANNED** (`{target_username}` — detected on join attempt)"
                if self.known_banned
                else f"🟢 Not Banned (`{target_username}`)"
            )
            return (
                "⚠️ Not configured (`ATERNOS_SESSION` missing)",
                ban_str,
                self.supervisor_state,
            )

        async with self._lock:
            def _op() -> tuple[str, str, str]:
                scraper = self._ensure_logged_in_sync(force_refresh=False)
                info = self._fetch_server_status_sync(scraper)
                label = str(info.get("label") or info.get("class") or "unknown").lower()
                status_num = info.get("status")

                if status_num == 1 or label == "online":
                    srv_line = f"🟢 Online (`{self.config.mc_host}`)"
                elif status_num in (2, 3, 10) or label in (
                    "starting",
                    "loading",
                    "preparing",
                    "queue",
                ):
                    srv_line = f"🟡 {label.capitalize()} (`{self.config.mc_host}`)"
                else:
                    srv_line = f"🔴 {label.capitalize()} (`{self.config.mc_host}`)"

                banned_players = self._fetch_banned_players_sync(scraper)
                is_banned = self.known_banned or any(
                    entry.casefold() == target_username.casefold()
                    for entry in banned_players
                )
                self.known_banned = is_banned

                if is_banned:
                    ban_line = f"🔴 **BANNED** (`{target_username}`)"
                else:
                    ban_line = f"🟢 Not Banned (`{target_username}`)"

                return srv_line, ban_line, self.supervisor_state

            try:
                return await asyncio.to_thread(_op)
            except Exception as exc:
                fallback_ban = (
                    f"🔴 **BANNED** (`{target_username}`)"
                    if self.known_banned
                    else f"🟢 Not Banned (`{target_username}`)"
                )
                return (
                    f"⚠️ Unavailable (`{exc}`)",
                    fallback_ban,
                    self.supervisor_state,
                )
