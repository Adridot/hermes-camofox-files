"""The Camofox server behind CAMOFOX_URL: HTTP calls, and which windows belong to the current task.

The official camofox plugin opens one tab per task and keeps its id to itself. Its user id and session key
are derived from the profile and the task, so the same derivation here finds the same tabs. The server lists
every popup under its opener's session key."""

import threading
import uuid
from dataclasses import dataclass, field

import requests

from hermes_sdk import Services

NO_TAB = "No browser session. Call browser_navigate first."


class Refused(Exception):
    """An expected failure, worded for the model."""


def _setting(services: Services, env: str, key: str) -> str:
    """The camofox plugin's own variable, else this plugin's setting (its config block is not readable)."""
    return (services.secrets.get(env) or str(services.settings.get(key) or "")).strip()


class Server:
    def __init__(self, services: Services) -> None:
        self.url = (services.secrets.get("CAMOFOX_URL") or "").strip().rstrip("/")
        key = (services.secrets.get("CAMOFOX_API_KEY") or "").strip()
        self.headers = {"Authorization": f"Bearer {key}"} if key else {}
        self.timeout = max(int(services.host_settings.get("browser.command_timeout") or 30), 5)

    def request(self, method: str, path: str, *, timeout: float | tuple[float, float] | None = None, **kwargs):
        response = requests.request(method, self.url + path, headers=self.headers,
                                    timeout=timeout or self.timeout, **kwargs)
        if response.status_code >= 400:
            try:
                detail = response.json().get("error")
            except (ValueError, AttributeError):
                detail = None
            finally:
                response.close()
            raise requests.HTTPError(f"Camofox answered HTTP {response.status_code}" + (f": {detail}" if detail else ""),
                                     response=response)
        return response

    def get(self, path: str, **params) -> dict:
        return self.request("GET", path, params=params).json()

    def post(self, path: str, body: dict, timeout: float | None = None) -> dict:
        return self.request("POST", path, json=body, timeout=timeout).json()


@dataclass
class Browser:
    """The windows of one task. ``home`` is the tab the camofox plugin drives ("" when that is unknown),
    ``current`` the window in use."""

    server: Server
    user: str
    key: str
    home: str = ""
    current: str = ""
    known: set[str] | None = None
    unread: bool = False  # refs are numbered per window: no action until the current one has been read
    follow: set[str] = field(default_factory=set)  # windows whose downloads are still awaited
    saved: set[str] = field(default_factory=set)  # downloads already returned
    retry: set[str] = field(default_factory=set)  # failed transfers, left to an explicit call
    lock: threading.Lock = field(default_factory=threading.Lock)

    def path(self, suffix: str, tab: str = "") -> str:
        return f"/tabs/{tab or self.current}/{suffix}"

    def get(self, suffix: str, tab: str = "", **params) -> dict:
        return self.server.get(self.path(suffix, tab), userId=self.user, **params)

    def post(self, suffix: str, body: dict | None = None, timeout: float | None = None) -> dict:
        return self.server.post(self.path(suffix), {"userId": self.user, **(body or {})}, timeout)

    def tabs(self) -> list[dict]:
        # Asked around every browser_* call: a stuck page must not hold each of them for the whole command timeout.
        listed = self.server.request("GET", "/tabs", params={"userId": self.user}, timeout=5).json().get("tabs") or []
        return [tab for tab in listed if tab.get("tabId") and tab.get("listItemId") == self.key]

    def use(self, tab: str) -> None:
        self.unread = self.unread or tab != self.current
        self.current = tab

    def look(self, landed: str | None = None) -> dict | None:
        """Refresh the known windows. A new one becomes current and is returned, as a browser brings it to
        the front. ``landed``: the URL browser_navigate has just opened, always in the camofox plugin's tab."""
        tabs = self.tabs()
        ids = [tab["tabId"] for tab in tabs]
        known, self.known = self.known, set(ids)
        self.follow &= self.known
        new = [tab for tab in tabs if known is not None and tab["tabId"] not in known]
        if self.home not in ids:
            self.home = ""
            if not known and len(ids) == 1:  # first look: the only window is the one the camofox plugin opened
                self.home, new = ids[0], []
            elif landed is not None:
                same = [tab for tab in new or tabs if tab.get("url") == landed]
                if new:
                    # On a cold server the camofox plugin asks twice, and both requests open the page: it drives the last.
                    own = same[-1] if same else new[0]
                    self.home, new = own["tabId"], [tab for tab in new if tab is not own and tab not in same]
                elif len(same) == 1:
                    self.home = same[0]["tabId"]
        if landed is not None and self.home:
            self.current, self.unread = self.home, False  # the reply carries a snapshot
        if not ids:
            self.current, self.unread = "", False
        elif self.current not in ids:
            self.current, self.unread = self.home or ids[-1], True
        if not new:
            return None
        previous, self.current, self.unread = self.current, new[-1]["tabId"], True
        # A download may start on any of these after this look: browser_get_downloads polls them all.
        self.follow |= {previous, *(tab["tabId"] for tab in new)}
        return {"tab_id": self.current, "url": new[-1].get("url", ""), "title": new[-1].get("title", ""),
                "previous_tab_id": previous,
                "note": "A new window opened and is now the current tab. Call browser_snapshot before clicking; "
                        "browser_tabs action=switch with previous_tab_id goes back."}


class Browsers:
    """Every task's windows, for the life of the plugin."""

    def __init__(self) -> None:
        self._open: dict[tuple[str, str], Browser] = {}

    def find(self, services: Services, task: str | None) -> Browser | None:
        """The task's browser when it has a tab, without ever opening one."""
        slot, server = (str(services.profile_home), task or "default"), Server(services)
        if not server.url:
            return None
        browser = self._open.get(slot)
        if browser is not None:
            browser.server = server
            if browser.known is None or browser.known:
                return browser
            del self._open[slot]  # its last look found no window left
        for user, key in _identities(services, slot[1]):
            browser = Browser(server, user, key)
            if browser.tabs():
                return self._open.setdefault(slot, browser)
        return None

    def need(self, services: Services, task: str | None) -> Browser:
        browser = self.find(services, task)
        if browser is None:
            raise Refused(NO_TAB)
        if browser.known is None:
            browser.look()
        return browser


def _identities(services: Services, task: str) -> list[tuple[str, str]]:
    """(user id, session key) pairs the camofox plugin may use for this task, in its order of precedence."""
    root = str(services.profile_home / "browser_auth" / "camofox")

    def digest(kind: str, *rest: str) -> str:
        return uuid.uuid5(uuid.NAMESPACE_URL, ":".join((f"camofox-{kind}", root, *rest))).hex

    pairs = []
    if user := _setting(services, "CAMOFOX_USER_ID", "user_id"):
        pairs.append((user, _setting(services, "CAMOFOX_SESSION_KEY", "session_key") or f"task_{task[:16]}"))
    if task.startswith("cron:") and task.split(":")[1]:
        agent = digest("agent", ":".join(task.split(":")[:2]))
        pairs.append((f"hermes_ag_{agent[:12]}", f"agent_{agent[:16]}"))
    pairs.append((f"hermes_{digest('user')[:10]}", f"task_{digest('session', task)[:16]}"))
    pairs.append((f"hermes_{digest('task', task)[:10]}", f"task_{task[:16]}"))
    return pairs
