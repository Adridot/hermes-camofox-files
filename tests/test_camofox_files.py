"""The plugin against an in-memory Camofox server, through the SDK's own test host: ``pytest tests`` with a
hermes-agent checkout (1.1.0 or later) on the Python path."""

import hashlib
import importlib.util
import json
import os
import pathlib
import re
import sys
import threading
import time
import uuid

import pytest
import requests

from hermes_sdk import ToolError, middleware
from hermes_sdk.testing import FakePolicy, FakeRedaction, FakeServices, TestHost

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("camofox_files", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
module = importlib.util.module_from_spec(_spec)
sys.modules["camofox_files"] = module
_spec.loader.exec_module(module)

TASK = "0a1b2c3d-task-of-the-test"


class Response:
    def __init__(self, status=200, data=None, body=b""):
        self.status_code, self.data, self.body = status, data, body

    def json(self):
        if self.data is None:
            raise ValueError("no JSON")
        return self.data

    def iter_content(self, chunk_size):
        yield from (self.body[i:i + chunk_size] for i in range(0, len(self.body), chunk_size)) if isinstance(
            self.body, bytes) else self.body

    def close(self):
        pass

    __enter__ = lambda self: self
    __exit__ = lambda self, *exc: None


class Camofox:
    """GET /tabs, the tab routes and the downloads of one browser user."""

    def __init__(self, user, key):
        self.user, self.key = user, key
        self.tabs, self.calls, self.files, self.routes, self.bodies = [], [], {}, {}, {}
        self.down, self.navigates = False, True

    def open(self, tab, url="https://shop.example/", key=None):
        self.tabs.append({"tabId": tab, "listItemId": key or self.key, "url": url, "title": tab})

    def download(self, tab, ident, body=b"", state="completed", **extra):
        self.files.setdefault(tab, []).append({"id": ident, "filename": f"{ident}.pdf", "state": state, **extra})
        self.bodies[ident] = body

    def actions(self, suffix):
        return [(tab, body) for tab, route, body in self.calls if route == suffix]

    def request(self, method, url, headers=None, timeout=None, params=None, json=None, stream=False):
        if self.down:
            raise requests.ConnectionError("refused")
        path, sent = url.removeprefix("http://camofox"), {**(params or {}), **(json or {})}
        if path == "/youtube/transcript":
            return Response(data=self.routes[path](sent))
        if path == "/tabs" and method == "GET":
            return Response(data={"tabs": list(self.tabs) if sent["userId"] == self.user else []})
        assert sent["userId"] == self.user
        if path == "/tabs":
            self.open("opened", sent["url"], sent["listItemId"])
            return Response(data={"tabId": "opened", "url": sent["url"]})
        _, _, tab, *rest = path.split("/")
        if not any(item["tabId"] == tab for item in self.tabs):
            return Response(404, {"error": "Tab not found"})
        if method == "DELETE":
            self.tabs = [item for item in self.tabs if item["tabId"] != tab]
            return Response(data={"ok": True})
        suffix = "/".join(rest)
        self.calls.append((tab, suffix, sent))
        if suffix == "downloads" and suffix not in self.routes:
            return Response(data={"downloads": self.files.get(tab, [])})
        if rest[0] == "downloads" and len(rest) == 3:
            body = self.bodies[rest[1]]
            return body if isinstance(body, Response) else Response(body=body)
        answer = self.routes.get(suffix, {"snapshot": f"page {tab}", "refsCount": 1} if suffix == "snapshot" else {"ok": True})
        answer = answer(sent) if callable(answer) else answer
        return answer if isinstance(answer, Response) else Response(data=answer)


class HostSettings(dict):
    def get(self, key):
        return super().get(key)


class Agent:
    """One task: ``do`` runs a tool the way Hermes does, middleware included. The official tools are played by
    ``official``, on the tab the camofox plugin opened."""

    def __init__(self, tmp_path, policy=None, **settings):
        self.home = tmp_path / "home"
        (self.home / "cache" / "documents").mkdir(parents=True)
        root = self.home / "browser_auth" / "camofox"
        user = "hermes_" + uuid.uuid5(uuid.NAMESPACE_URL, f"camofox-task:{root}:{TASK}").hex[:10]
        self.server, self.main, self.reached = Camofox(user, f"task_{TASK[:16]}"), "main", []
        self.host_settings = HostSettings({"display.language": "de"})
        self.services = FakeServices(settings=settings, secrets={"CAMOFOX_URL": "http://camofox/"},
                                     profile_home=self.home, host_settings=self.host_settings, tools=self,
                                     policy=policy or FakePolicy(blocked_hosts={"blocked.youtube.com"}),
                                     redaction=FakeRedaction(secrets=["sk-secret"]))
        self.host = TestHost(module.plugin, services=self.services)

    def call(self, name, args):  # services.tools
        return self.do(name, args)

    def official(self, name, args):
        self.reached.append((name, dict(args)))
        if name == "browser_navigate":
            if not self.server.tabs:
                self.server.open(self.main, args["url"])
            if not self.server.navigates:
                return {"success": False, "error": "The page stayed blank."}
            self.server.tabs[0]["url"] = args["url"]
            return {"success": True, "url": args["url"]}
        return {"success": True}

    def do(self, name, args=None, effect=lambda: None, task=TASK):
        args = args or {}

        def next_call(replacement=None):
            effect()
            if name in module.plugin._tools:
                result = self.host.call_tool(name, args, task_id=task)
                if isinstance(result, ToolError):
                    result = {"error": result.message, **result.details}
            else:
                result = self.official(name, args)
            return middleware.Forward(json.dumps(result))

        ctx = middleware.MiddlewareContext("camofox-files", None, self.services.to_services())
        event = middleware.ToolExecution(tool_name=name, args=args, original_args=args, task_id=task)
        return json.loads(module.follow_windows(ctx, event, next_call).value)

    def browse(self):
        self.do("browser_navigate", {"url": "https://shop.example/"})
        return self


@pytest.fixture
def agent(tmp_path, monkeypatch):
    module.browsers._open.clear()
    agent = Agent(tmp_path)
    monkeypatch.setattr(requests, "request", lambda *a, **kw: agent.server.request(*a, **kw))
    with agent.host:
        yield agent.browse()


def documents(agent):
    return sorted(path.name for path in (agent.home / "cache" / "documents").iterdir())


# ---- Finding the task's tab ----

def test_no_tab_means_navigate_first(agent):
    assert "browser_navigate first" in agent.do("browser_links", task="another task")["error"]


@pytest.mark.parametrize("kind", ["managed", "cron", "fixed"])
def test_every_identity_of_the_camofox_plugin_is_found(agent, kind):
    root, task = agent.home / "browser_auth" / "camofox", "cron:job42:run1" if kind == "cron" else TASK
    digest = lambda *parts: uuid.uuid5(uuid.NAMESPACE_URL, ":".join(map(str, parts))).hex
    user, key = {
        "managed": ("hermes_" + digest("camofox-user", root)[:10], "task_" + digest("camofox-session", root, task)[:16]),
        "cron": ("hermes_ag_" + digest("camofox-agent", root, "cron:job42")[:12],
                 "agent_" + digest("camofox-agent", root, "cron:job42")[:16]),
        "fixed": ("me", f"task_{task[:16]}")}[kind]
    module.browsers._open.clear()
    services = FakeServices(settings={"user_id": "me"} if kind == "fixed" else {}, profile_home=agent.home,
                            secrets={"CAMOFOX_URL": "http://camofox"}, host_settings=agent.host_settings).to_services()
    agent.server.user, agent.server.key = user, key
    agent.server.tabs = []
    agent.server.open("theirs")
    assert module.browsers.need(services, task).current == "theirs"


def test_tabs_of_other_sessions_are_never_touched(agent):
    agent.server.open("foreign", key="task_other")
    assert [tab["tab_id"] for tab in agent.do("browser_tabs")["tabs"]] == ["main"]
    assert "Unknown tab_id" in agent.do("browser_tabs", {"action": "close", "tab_id": "foreign"})["error"]


# ---- Windows ----

def test_the_only_window_is_the_main_one_after_a_restart(agent):
    module.browsers._open.clear()
    assert agent.do("browser_snapshot")["success"] and agent.do("browser_vision", {"question": "?"})["success"]
    assert [name for name, _ in agent.reached][-2:] == ["browser_snapshot", "browser_vision"]


def test_a_failed_first_navigation_is_not_a_new_window(agent):
    module.browsers._open.clear()
    agent.server.tabs.clear()
    agent.server.navigates = False
    assert "new_window" not in agent.do("browser_navigate", {"url": "https://shop.example/file.zip"})
    assert agent.do("browser_vision", {"question": "?"})["success"]


def test_a_cold_server_opening_the_page_twice_is_not_a_new_window(agent):
    module.browsers._open.clear()
    agent.server.tabs.clear()

    def effect():
        agent.server.open("orphan", "https://shop.example/")
        agent.server.open("driven", "https://shop.example/")
        agent.server.open("ad", "https://ads.example/")
    result = agent.do("browser_navigate", {"url": "https://shop.example/"}, effect=effect)
    assert result["new_window"]["tab_id"] == "ad" and result["new_window"]["previous_tab_id"] == "driven"


def test_listing_windows_never_waits_for_the_command_timeout(agent, monkeypatch):
    waits, request = [], agent.server.request
    monkeypatch.setattr(requests, "request", lambda method, url, **kw: (
        waits.append(kw["timeout"]) if url.endswith("/tabs") else None, request(method, url, **kw))[1])
    agent.host_settings["browser.command_timeout"] = 90
    agent.do("browser_click", {"ref": "e1"})
    assert waits == [5, 5]


def test_popup_becomes_current_and_official_tools_follow_it(agent):
    result = agent.do("browser_click", {"ref": "@e1"}, effect=lambda: agent.server.open("chat", "https://shop.example/chat"))
    assert result["success"] and result["new_window"]["previous_tab_id"] == "main"
    agent.reached.clear()
    assert "Nothing was sent" in agent.do("browser_click", {"ref": "@e1"})["error"]
    assert agent.do("browser_snapshot")["snapshot"] == "page chat"
    assert agent.do("browser_click", {"ref": "@e2"})["clicked"] == "e2"
    assert agent.do("browser_type", {"ref": "e3", "text": "hello"})["success"]
    assert agent.do("browser_press", {"key": "Enter"})["pressed"] == "Enter"
    assert agent.do("browser_scroll", {"direction": "down"})["success"]
    assert not agent.reached
    assert agent.server.actions("click") == [("chat", {"userId": agent.server.user, "ref": "e2"})]
    assert len(agent.server.actions("scroll")) == 5


def test_late_popup_never_receives_an_opener_action(agent):
    agent.server.open("late")
    refused = agent.do("browser_click", {"ref": "e1"})
    assert "Nothing was sent" in refused["error"] and refused["new_window"]["tab_id"] == "late"
    assert [name for name, _ in agent.reached] == ["browser_navigate"]


def test_switching_back_needs_a_snapshot_then_uses_the_official_tool(agent):
    agent.server.open("pop")
    agent.do("browser_snapshot")
    agent.do("browser_tabs", {"action": "switch", "tab_id": "main"})
    assert agent.server.actions("activate")[0][0] == "main"
    assert "Nothing was sent" in agent.do("browser_click", {"ref": "e1"})["error"]
    agent.do("browser_snapshot")
    agent.do("browser_click", {"ref": "e1"})
    assert [name for name, _ in agent.reached][-2:] == ["browser_snapshot", "browser_click"]


def test_what_only_works_in_the_main_window_says_so(agent):
    agent.server.open("pop")
    agent.do("browser_snapshot")
    for name in ("browser_vision", "browser_get_images"):
        assert "tab_id=main" in agent.do(name, {"question": "?"})["error"]
    assert "tab_id=main" in agent.do("browser_vault", {"action": "fill"})["error"]
    assert agent.do("browser_vault", {"action": "list"})["success"]
    agent.host_settings["browser.restrict_evaluate"] = True
    assert "restrict_evaluate" in agent.do("browser_console", {"expression": "1"})["error"]


def test_navigation_returns_to_the_main_window(agent):
    agent.server.open("pop")
    agent.do("browser_snapshot")
    agent.do("browser_navigate", {"url": "https://shop.example/2"})
    agent.do("browser_click", {"ref": "e1"})
    assert agent.reached[-1][0] == "browser_click"


def test_closed_main_window_leaves_the_other_one_usable(agent):
    agent.server.open("pop")
    agent.do("browser_snapshot")
    agent.server.tabs.pop(0)
    agent.reached.clear()
    assert agent.do("browser_click", {"ref": "e1"})["success"] and not agent.reached
    assert "browser_navigate" in agent.do("browser_vision", {"question": "?"})["error"]


def test_server_down_never_sends_an_action_to_the_wrong_window(agent):
    agent.server.open("pop")
    agent.do("browser_snapshot")
    agent.reached.clear()
    agent.server.down = True
    assert "did not answer" in agent.do("browser_click", {"ref": "e1"})["error"] and not agent.reached


def test_last_window_closed_then_browsing_again(agent):
    agent.server.tabs.clear()
    assert "browser_navigate first" in agent.do("browser_links")["error"]
    agent.browse()
    agent.reached.clear()
    assert agent.do("browser_click", {"ref": "e1"})["success"] and agent.reached


def test_open_and_close(agent):
    assert agent.do("browser_tabs", {"action": "open", "url": "https://b.example/"})["tab_id"] == "opened"
    assert "Nothing was sent" in agent.do("browser_press", {"key": "Enter"})["error"]
    assert agent.do("browser_tabs", {"action": "close", "tab_id": "opened"})["current_tab_id"] == "main"


def test_other_tools_and_tasks_without_a_tab_pass_through(agent):
    assert agent.do("read_file")["success"] and agent.do("browser_click", {"ref": "e1"}, task="other")["success"]


@pytest.mark.parametrize("count,threshold", [(400, 3000), (1400, 3000), (3000, 15000), (3000, 200000)])
def test_long_snapshot_of_a_followed_window_is_read_to_the_end(agent, count, threshold):
    rows = [f"- row {i} é😀 " + "x" * (i % 90) for i in range(count)]
    units = "\n".join(rows).encode("utf-16-le")

    def window(sent):  # camofox-browser's lib/snapshot.js
        cut = lambda a, b=None: units[2 * a:None if b is None else 2 * b].decode("utf-16-le", "surrogatepass")
        total, budget = len(units) // 2, 80_000 - 5000 - 200
        if total <= 80_000:
            return {"snapshot": cut(0), "truncated": False, "totalChars": total}
        start = min(sent["offset"], total - 5000)
        end = start + budget
        more = end < total - 5000
        marker = f"\n[... truncated at char {end} of {total}. ...]\n" if more else "\n"
        return {"snapshot": cut(start, end) + marker + cut(total - 5000), "truncated": True, "totalChars": total,
                "hasMore": more}
    agent.host_settings["browser.snapshot_threshold"] = threshold
    agent.server.routes["snapshot"] = window
    agent.server.open("pop")
    seen, result = [], agent.do("browser_snapshot")
    while True:
        seen += result["snapshot"].split("\n")
        if "next_offset" not in result:
            break
        result = agent.do("browser_snapshot", {"offset": result["next_offset"]})
    assert seen == rows


# ---- Downloads ----

def test_click_returns_its_download_once(agent):
    result = agent.do("browser_click", {"ref": "e1"}, effect=lambda: agent.server.download("main", "bill", b"%PDF"))
    file = result["downloads"]["files"][0]
    assert pathlib.Path(file["path"]).read_bytes() == b"%PDF" and file["sha256"] == hashlib.sha256(b"%PDF").hexdigest()
    assert oct(os.stat(file["path"]).st_mode)[-3:] == "600"
    assert agent.do("browser_get_downloads")["files"] == []


class NotMounted(FakePolicy):
    def cache_path(self, path):
        raise ValueError("No agent-visible cache path")


def test_download_outside_the_sandbox_is_still_returned(tmp_path, monkeypatch):
    module.browsers._open.clear()
    agent = Agent(tmp_path, policy=NotMounted())
    monkeypatch.setattr(requests, "request", lambda *a, **kw: agent.server.request(*a, **kw))
    with agent.host:
        agent.browse().server.download("main", "bill", b"%PDF")
        file = agent.do("browser_get_downloads")["files"][0]
    assert pathlib.Path(file["path"]).read_bytes() == b"%PDF" and "cannot read" in file["path_note"]


def test_same_name_never_overwrites(agent):
    (agent.home / "cache" / "documents" / "bill.pdf").write_bytes(b"old")
    agent.server.download("main", "bill", b"new")
    assert agent.do("browser_get_downloads")["files"][0]["filename"] != "bill.pdf"
    assert (agent.home / "cache" / "documents" / "bill.pdf").read_bytes() == b"old"


def test_opener_download_survives_the_popup_it_opened(agent):
    def effect():
        agent.server.download("main", "bill", state="in_progress")
        agent.server.open("pop")
    assert agent.do("browser_click", {"ref": "e1"}, effect=effect)["downloads"]["in_progress"] == ["bill.pdf"]
    agent.server.files["main"][0]["state"], agent.server.bodies["bill"] = "completed", b"late"
    result = agent.do("browser_get_downloads")
    assert result["files"][0]["tab_id"] == "main"


def test_corrupt_transfer_is_dropped_and_retried_only_on_request(agent):
    agent.server.download("main", "bill", b"bad", bytes=4, sha256=hashlib.sha256(b"good").hexdigest())
    failed = agent.do("browser_click", {"ref": "e1"})["downloads"]["failed"][0]
    assert failed["retryable"] and not documents(agent)
    assert "downloads" not in agent.do("browser_press", {"key": "Tab"})
    agent.server.bodies["bill"] = b"good"
    assert agent.do("browser_get_downloads")["files"]


def test_denied_transfer_is_final_and_leaks_nothing(agent):
    agent.server.download("main", "bill", Response(403, {"error": "secret detail"}))
    result = agent.do("browser_get_downloads")
    assert not result["success"] and "secret" not in json.dumps(result) and not result["failed"][0]["retryable"]
    assert not agent.do("browser_get_downloads").get("failed")


def test_size_limit_stops_the_stream(agent):
    services = FakeServices(settings={"max_download_bytes": 10}, profile_home=agent.home).to_services()
    chunks = iter([b"x" * 8, b"x" * 8, b"never read"])
    with pytest.raises(module.files._TooLarge):
        module.files.save(services, {"filename": "big"}, chunks)
    assert not documents(agent) and next(chunks) == b"never read"


def test_large_download_is_streamed(agent):
    chunk = b"\0" * 1024 * 1024
    agent.server.download("main", "big", Response(body=(chunk for _ in range(64))), bytes=64 * len(chunk))
    assert agent.do("browser_get_downloads")["files"][0]["bytes"] == 64 * len(chunk)


def test_pdf_on_screen(agent):
    def capture(sent):
        agent.server.download("main", "shown", b"%PDF")
        return {"ok": True}
    agent.server.routes["fetch-current-resource"] = capture
    assert agent.do("browser_get_downloads", {"current_pdf": True})["files"][0]["filename"] == "shown.pdf"


def test_parallel_polls_return_one_copy(agent):
    agent.server.download("main", "bill", b"%PDF")
    results = []
    threads = [threading.Thread(target=lambda: results.append(agent.do("browser_get_downloads"))) for _ in range(6)]
    [thread.start() for thread in threads], [thread.join() for thread in threads]
    assert sum(len(result["files"]) for result in results) == 1 and documents(agent) == ["bill.pdf"]


def test_file_names_are_made_safe():
    assert module.files._filename("../../etc/pass\u202ewd\0.pdf") == "_.._etc_pass_wd_.pdf"
    name = module.files._filename("é" * 300 + ".pdf")
    assert name.endswith(".pdf") and len(name.encode()) <= 200


# ---- Uploads ----

@pytest.fixture
def uploads(tmp_path):
    folder, home = tmp_path / "uploads", tmp_path / "up-home"
    folder.mkdir(), (home / "cache" / "documents").mkdir(parents=True)
    return folder, home, FakeServices(settings={"uploads_dir": str(folder), "server_uploads_dir": "/data/uploads"},
                                      secrets={"CAMOFOX_URL": "http://camofox"}, profile_home=home).to_services()


def test_upload_copies_a_cache_file_and_prunes_old_copies(uploads):
    folder, home, services = uploads
    old = folder / "hermes-upload-old"
    old.mkdir(), os.utime(old, (time.time() - 90000,) * 2)
    (home / "cache" / "documents" / "id.pdf").write_bytes(b"id")
    path = module.files.stage_upload(services, str(home / "cache" / "documents" / "id.pdf"))
    assert re.fullmatch(r"/data/uploads/hermes-upload-\w+/id\.pdf", path) and not old.exists()
    assert (folder / path.removeprefix("/data/uploads/")).read_bytes() == b"id"
    assert module.can_upload(services)


def test_upload_refuses_everything_else(uploads):
    folder, home, services = uploads
    (home / ".env").write_text("KEY=1")
    (home / "cache" / "documents" / "link").symlink_to(home / ".env")
    for path in (home / ".env", home / "cache" / "documents" / "link", home / "cache" / "documents" / ".." / ".." / ".env",
                 "/etc/passwd"):
        with pytest.raises(module.Refused):
            module.files.stage_upload(services, str(path))
    assert not list(folder.iterdir())


def test_upload_accepts_the_path_a_sandbox_sees(uploads):
    folder, home, _ = uploads

    class Sandbox(FakePolicy):
        def cache_path(self, path):
            return path.replace(str(home), "/root/.hermes")
    services = FakeServices(settings={"uploads_dir": str(folder)}, profile_home=home, policy=Sandbox()).to_services()
    (home / "cache" / "documents" / "id.pdf").write_bytes(b"id")
    (home / ".env").write_text("KEY=1")
    assert module.files.stage_upload(services, "/root/.hermes/cache/documents/id.pdf").startswith(str(folder))
    with pytest.raises(module.Refused):
        module.files.stage_upload(services, "/root/.hermes/cache/documents/../../.env")


def test_upload_works_when_the_sandbox_has_no_cache_folder(uploads):
    folder, home, _ = uploads
    services = FakeServices(settings={"uploads_dir": str(folder)}, profile_home=home, policy=NotMounted()).to_services()
    (home / "cache" / "documents" / "id.pdf").write_bytes(b"id")
    assert module.files.stage_upload(services, str(home / "cache" / "documents" / "id.pdf")).startswith(str(folder))


def test_upload_fills_the_chosen_field_only(tmp_path, monkeypatch):
    module.browsers._open.clear()
    (tmp_path / "up").mkdir()
    agent, steps, moves = Agent(tmp_path, uploads_dir=str(tmp_path / "up")), [], True
    monkeypatch.setattr(requests, "request", lambda *a, **kw: agent.server.request(*a, **kw))
    fields = [{"nth": 1, "field": "Front"}, {"nth": 2, "field": "Back"}]

    def evaluate(sent):
        step, nth = json.loads("[" + sent["expression"].rsplit("(", 1)[1].rstrip(")") + "]")
        steps.append((step, nth))
        return {"result": {"list": {"fields": fields}, "prepare": {}, "move": {"attached": "Back"} if moves else {}}[step]}
    agent.server.routes.update(evaluate=evaluate, upload={"ok": True, "via": "direct_input"})
    path = agent.home / "cache" / "documents" / "id.pdf"
    path.write_bytes(b"id")
    with agent.host:
        agent.browse()
        assert agent.do("browser_upload_file", {"path": str(path), "ref": "e3"})["fields"] == fields
        assert "without nth" not in agent.do("browser_upload_file", {"path": str(path), "nth": 3})["error"]
        assert not agent.server.actions("upload")
        steps.clear()
        assert agent.do("browser_upload_file", {"path": str(path), "nth": 2})["field"] == "Back"
        assert steps == [("list", 2), ("prepare", 2), ("move", 2)]
        moves = False
        assert "page changed" in agent.do("browser_upload_file", {"path": str(path), "nth": 2})["error"]
        fields[1:], steps[:] = [], []
        assert agent.do("browser_upload_file", {"path": str(path)})["success"] and steps == [("list", 0)]


def test_upload_is_off_without_a_folder(agent):
    assert not agent.host.is_tool_available("browser_upload_file") and agent.host.is_tool_available("browser_tabs")


# ---- Reading and clicking ----

def test_links_filter_and_pages(agent):
    links = [{"text": f"Doc {i}", "url": f"https://x/{i}.{'pdf' if i % 2 else 'html'}"} for i in range(10)]
    agent.server.routes["links"] = lambda sent: {
        "links": links[sent["offset"]:sent["offset"] + sent["limit"]], "pagination": {"total": 10}}
    result = agent.do("browser_links", {"contains": "PDF", "limit": 3})
    assert result["total"] == 5 and len(result["links"]) == 3 and result["next_offset"] == 3
    assert "next_offset" not in agent.do("browser_links", {"offset": 5})


def test_actionables_keep_only_useful_keys(agent):
    agent.server.routes["actionables"] = {
        "url": "u", "actionables": [{"ref": "e1", "role": "button", "label": "Go", "disabled": False, "box": [1]},
                                    {"ref": "e2", "visible": False}],
        "inputs": [{"ref": "e3", "label": "Mail", "inputType": "email", "state": {"visible": True, "readOnly": True}}]}
    agent.server.open("pop")
    result = agent.do("browser_actionables")
    assert [route for tab, route, _ in agent.server.calls if tab == "pop"] == ["snapshot", "actionables"]
    assert result["actionables"] == [{"ref": "e1", "role": "button", "label": "Go"}]
    assert result["inputs"] == [{"ref": "e3", "label": "Mail", "type": "email", "read_only": True}]


def test_tables(agent):
    agent.server.routes["snapshot"] = {"snapshot": "", "structure": {"tables": [
        {"tableId": "t1", "headers": ["A"], "rowCount": 3, "rows": [[1], [2], [3], [4]]}]}}
    agent.server.routes["tables/t1/rows"] = {"rows": [{"A": 1}, {"A": 2}], "totalRows": 3, "offset": 0, "fields": ["A"]}
    assert agent.do("browser_table_rows")["tables"][0]["first_rows"] == [[1], [2], [3]]
    assert agent.do("browser_table_rows", {"table_id": "t1"})["next_offset"] == 2
    agent.server.routes["tables/t9/rows"] = Response(404, {"error": "Rendered table not found or unavailable"})
    assert "without table_id" in agent.do("browser_table_rows", {"table_id": "t9"})["error"]


def test_extract(agent):
    agent.server.routes["extract"] = lambda sent: {"ok": True, "data": {
        name: value["x-ref"] for name, value in sent["schema"]["properties"].items()}}
    assert agent.do("browser_extract", {"fields": {"price": "@e4"}})["data"] == {"price": "e4"}


def test_wait(agent):
    agent.server.routes["wait"] = lambda sent: {"ready": True, "selector": sent.get("selector"), "state": sent.get("state")}
    assert agent.do("browser_wait", {"selector": "#x"})["snapshot"] == "page main"
    agent.server.routes["wait"] = {"ready": True}
    assert "1.20" in agent.do("browser_wait", {"selector": "#x"})["error"]
    agent.server.routes["wait"] = Response(408, {"code": "selector_timeout"})
    assert "still open" in agent.do("browser_wait", {"selector": "#x"})["error"]


def test_click_css_clicks_only_one_uncovered_match(agent):
    for found, expected in (({"count": 2, "candidates": ["a", "b"]}, "pass nth"), ({"count": 0}, "0 visible"),
                            ({"count": 1, "covered_by": "<div>"}, "covered by")):
        agent.server.routes["evaluate"] = {"result": found}
        assert expected in agent.do("browser_click_css", {"text": "Send"})["error"]
    assert not agent.server.actions("click")
    agent.server.routes["evaluate"] = {"result": {"count": 1, "element": "<div>"}}
    assert agent.do("browser_click_css", {"text": "Send"})["clicked"] == "<div>" and agent.server.actions("click")


def test_page_text_in_a_refusal_is_redacted(agent):
    agent.server.routes["evaluate"] = {"result": {"count": 1, "covered_by": "<div>sk-secret</div>"}}
    error = agent.do("browser_click_css", {"text": "Send"})["error"]
    assert "[REDACTED]" in error and "sk-secret" not in error


# ---- Sites ----

@pytest.mark.parametrize("url", ["http://10.0.0.1/?u=youtu.be/abcdefghijk", "https://notyoutube.com/watch?v=abcdefghijk",
                                 "https://blocked.youtube.com/watch?v=abcdefghijk"])
def test_transcript_only_opens_allowed_youtube_urls(agent, url):
    agent.server.routes["/youtube/transcript"] = lambda sent: pytest.fail("sent to the server")
    assert agent.do("browser_youtube_transcript", {"url": url})["error"]


def test_search_follows_the_user_language(agent):
    agent.do("browser_search", {"site": "wikipedia", "query": "a b&c"})
    assert agent.reached[-1] == ("browser_navigate", {"url": "https://de.wikipedia.org/wiki/Special:Search?search=a%20b%26c"})
    agent.do("browser_search", {"site": "amazon", "query": "x"})
    assert agent.reached[-1][1]["url"] == "https://www.amazon.com/s?k=x"


def test_transcript_prefers_a_known_language(agent):
    asked = []

    def captions(sent):
        asked.append(sent["languages"][0])
        titled = {"video_title": "T", "language": "en"} if asked[-1] == "en" else {}
        return {"status": "ok", "transcript": "x" * 30_001, "video_id": "v1", **titled}
    agent.server.routes["/youtube/transcript"] = captions
    result = agent.do("browser_youtube_transcript", {"url": "https://youtu.be/v1"})
    assert asked == ["de", "en"] and result["language"] == "en" and len(result["transcript"]) == 30_000
    assert len(pathlib.Path(result["full_transcript"]).read_text()) == 30_001
