"""camofox-files against a stand-in for the camofox plugin. Run from a Hermes checkout's Python:
``python tests/test_camofox_files.py`` (with hermes-agent on sys.path) or ``pytest tests``."""

import functools
import hashlib
import importlib.util
from unittest.mock import patch
import json
import os
import pathlib
import sys
import tempfile
import time
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("camofox_files", ROOT / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeClient:
    """Records calls and answers the three camofox-browser file routes."""

    def __init__(self, config):
        self.config, self.calls = config, []
        self.downloads, self.bodies, self.current_pdf = [], {}, None

    def get_camofox_config(self):
        return self.config

    def tab_path(self, session, suffix):
        return f"/tabs/{session['tab_id']}/{suffix}"

    def user_params(self, session):
        return {"userId": session["user_id"]}

    def post(self, path, body):
        self.calls.append(("POST", path, body))
        if path.endswith("/fetch-current-resource"):
            if self.current_pdf is None:
                raise RuntimeError("415: Current resource is not a PDF")
            did = f"pdf-{len(self.downloads)}"
            self.downloads.append({"id": did, "filename": "document.pdf", "state": "completed"})
            self.bodies[did] = self.current_pdf
            return {"download": {"id": did}}
        return {"ok": True, "via": "direct_input"}

    def get(self, path, params=None):
        return {"downloads": self.downloads}

    def get_raw(self, path, params=None):
        return SimpleNamespace(content=self.bodies[path.split("/")[-2]])


def _env():
    home = pathlib.Path(tempfile.mkdtemp(dir=os.environ["CAMOFOX_TEST_ROOT"]))
    os.environ["HERMES_HOME"] = str(home)
    os.environ.pop("TERMINAL_ENV", None)
    uploads = home / "uploads"
    uploads.mkdir()
    documents = home / "cache" / "documents"
    documents.mkdir(parents=True)
    client = FakeClient({"uploads_dir": str(uploads), "server_uploads_dir": "/data/uploads"})
    session = {"tab_id": "t1", "user_id": "u1"}

    def with_tab(task_id, body, read_only=False):
        try:
            return body(session)
        except Exception as e:
            return json.dumps({"success": False, "error": str(e)})

    browser = SimpleNamespace(
        client=client, policy=SimpleNamespace(redact_output=lambda v: v), check_camofox_configured=lambda: True,
        _with_tab=with_tab, _dumps=json.dumps, _fail=lambda m: json.dumps({"success": False, "error": m}))
    plugin = _load()
    plugin._camofox = lambda: browser
    return plugin, client, home, uploads, documents


def test_upload_stages_cache_file_and_sends_server_path():
    plugin, client, _, uploads, documents = _env()
    (documents / "cv.pdf").write_bytes(b"%PDF")
    result = json.loads(plugin.handle_upload_file({"path": str(documents / "cv.pdf"), "ref": "@e7"}))
    assert result == {"success": True, "uploaded": "cv.pdf", "via": "direct_input"}
    _, path, body = client.calls[0]
    assert path == "/tabs/t1/upload" and body["ref"] == "e7"
    assert body["path"].startswith("/data/uploads/hermes-upload-") and body["path"].endswith("/cv.pdf")
    assert (uploads / body["path"].removeprefix("/data/uploads/")).read_bytes() == b"%PDF"


def test_upload_refuses_files_outside_the_cache():
    plugin, client, home, _, documents = _env()
    (home / ".env").write_text("KEY=1")
    (documents / "link.txt").symlink_to(home / ".env")
    for path in (home / ".env", documents / ".." / ".." / ".env", documents / "link.txt"):
        result = json.loads(plugin.handle_upload_file({"path": str(path)}))
        assert result["success"] is False and "Hermes cache" in result["error"]
    assert not client.calls


def test_upload_off_without_uploads_dir():
    plugin, client, _, _, documents = _env()
    client.config = {}
    (documents / "a.txt").write_text("a")
    assert "uploads_dir" in json.loads(plugin.handle_upload_file({"path": str(documents / "a.txt")}))["error"]
    assert plugin.check_upload_available() is False


def test_old_staging_dirs_are_pruned():
    plugin, _, _, uploads, documents = _env()
    old, other = uploads / "hermes-upload-old", uploads / "other"
    old.mkdir(), other.mkdir()
    for d in (old, other):
        os.utime(d, (time.time() - 2 * 86400,) * 2)
    (documents / "a.txt").write_text("a")
    plugin.handle_upload_file({"path": str(documents / "a.txt")})
    assert not old.exists() and other.exists()


def test_downloads_saved_once_without_overwrite():
    plugin, client, _, _, documents = _env()
    (documents / "facture.pdf").write_bytes(b"old")
    client.downloads = [{"id": "d1", "filename": "facture.pdf", "state": "completed"},
                        {"id": "d2", "filename": "../../.env", "state": "completed"},
                        {"id": "d3", "filename": "big.zip", "state": "in_progress"},
                        {"id": "d4", "filename": "bad.pdf", "state": "failed", "failure": "canceled"}]
    client.bodies = {"d1": b"new", "d2": b"x"}
    result = json.loads(plugin.handle_get_downloads({}))
    names = [f["filename"] for f in result["files"]]
    assert names[0].startswith("facture-") and (documents / "facture.pdf").read_bytes() == b"old"
    assert all(os.path.dirname(f["path"]) == str(documents) for f in result["files"])
    assert result["in_progress"] == ["big.zip"] and [(f["filename"], f["error"]) for f in result["failed"]] == [("bad.pdf", "canceled")]
    again = json.loads(plugin.handle_get_downloads({}))
    assert again["files"] == [] and again["in_progress"] == ["big.zip"]


def test_current_pdf_is_captured_first():
    plugin, client, _, _, documents = _env()
    assert json.loads(plugin.handle_get_downloads({"current_pdf": True}))["success"] is False
    client.current_pdf = b"%PDF-inline"
    result = json.loads(plugin.handle_get_downloads({"current_pdf": "true"}))
    assert result["files"][0]["filename"] == "document.pdf"
    assert (documents / "document.pdf").read_bytes() == b"%PDF-inline"


def _completed_inline_download(status=404, corrupt=False):
    import base64
    import hashlib
    from requests import HTTPError, Response

    plugin, client, _, _, documents = _env()
    content = b"original captured bytes"
    item = {"id": "d1", "filename": "book.epub", "state": "completed",
            "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}

    def get(path, params=None):
        client.calls.append(("GET", path, params))
        result = dict(item)
        if params and params.get("includeData"):
            result["dataBase64"] = base64.b64encode(b"tampered" if corrupt else content).decode()
        return {"downloads": [result]}

    def get_raw(path, params=None):
        response = Response()
        response.status_code = status
        raise HTTPError("Download content route failed", response=response)

    client.get, client.get_raw = get, get_raw
    return plugin, client, documents, content


def test_completed_download_uses_same_user_inline_api_after_content_404():
    plugin, client, documents, content = _completed_inline_download()
    result = json.loads(plugin.handle_get_downloads({}))
    assert result["success"] and (documents / "book.epub").read_bytes() == content
    assert result["files"][0]["transfer_method"] == "inline_compatibility"
    fallback = [call for call in client.calls if call[2].get("includeData")]
    assert len(fallback) == 1 and fallback[0][1] == "/tabs/t1/downloads"
    assert fallback[0][2]["userId"] == "u1" and fallback[0][2]["maxBytes"] == 20971520
    assert fallback[0][2]["includeData"] == "true"


def test_twenty_404s_share_one_inline_response():
    plugin, client, documents, _ = _completed_inline_download()
    get = client.get
    def batch(path, params=None):
        body = get(path, params)["downloads"][0]
        return {"downloads": [dict(body, id=str(i), filename=f"{i}.epub") for i in range(20)]}
    client.get = batch
    result = json.loads(plugin.handle_get_downloads({}))
    assert len(result["files"]) == len(list(documents.iterdir())) == 20
    assert len([c for c in client.calls if c[2].get("includeData")]) == 1


def test_partial_download_error_keeps_success_and_allows_retry():
    plugin, client, _, _, _ = _env()
    client.downloads = [dict(id=i, filename=i, state="completed") for i in ("a", "b")]
    client.bodies["a"] = b"first"
    result = json.loads(plugin.handle_get_downloads({}))
    assert result["files"][0]["filename"] == "a" and result["failed"][0]["filename"] == "b"
    client.bodies["b"] = b"second"
    again = json.loads(plugin.handle_get_downloads({}))
    assert [f["filename"] for f in again["files"]] == ["b"]


def test_inline_compatibility_rejects_bytes_that_differ_from_capture():
    plugin, _, documents, _ = _completed_inline_download(corrupt=True)
    result = json.loads(plugin.handle_get_downloads({}))
    assert not result["success"] and not list(documents.iterdir())
    assert "capture metadata" in result["error"]


def test_inline_compatibility_does_not_retry_an_authorization_denial():
    plugin, client, documents, _ = _completed_inline_download(status=403)
    result = json.loads(plugin.handle_get_downloads({}))
    assert not result["success"] and not list(documents.iterdir())
    assert not any(call[2].get("includeData") for call in client.calls)


class FakeTabsClient:
    """GET /tabs, POST /tabs, activate and DELETE /tabs/<id>, for one session."""

    def __init__(self):
        self.session = {"tab_id": "opener", "user_id": "u1", "session_key": "task_a"}
        self.tabs = [{"tabId": "opener", "listItemId": "task_a", "url": "https://shop/contact", "title": "Contact"},
                     {"tabId": "other", "listItemId": "task_b", "url": "https://x", "title": "Other session"}]
        self.calls, self.downloads, self.bodies = [], [], {}

    def get_session(self, task_id):
        return self.session

    def user_params(self, session):
        return {"userId": session["user_id"]}

    def tab_path(self, session, suffix):
        return f"/tabs/{session['tab_id']}/{suffix}"

    def get(self, path, params=None):
        if path.endswith("/downloads"):
            return {"downloads": list(self.downloads)}
        return {"tabs": list(self.tabs)}

    def get_raw(self, path, params=None):
        return SimpleNamespace(content=self.bodies[path.split("/")[-2]])

    def post(self, path, body):
        self.calls.append(("POST", path))
        return {"ok": True}

    def create_tab(self, body):
        self.tabs.append({"tabId": "second", "listItemId": body["listItemId"], "url": body["url"], "title": ""})
        return {"tabId": "second", "url": body["url"]}

    def delete(self, path, body=None):
        self.calls.append(("DELETE", path))
        self.tabs = [t for t in self.tabs if t["tabId"] != path.rsplit("/", 1)[-1]]
        return {"ok": True}

    def resync_tab(self, session):
        mine = [t for t in self.tabs if t["listItemId"] == session["session_key"]]
        session["tab_id"] = mine[-1]["tabId"] if mine else None


def _windows(snapshot=None):
    client, seen = FakeTabsClient(), []

    def run_on_tab(session, body, read_only=False):
        return body(session)

    browser = SimpleNamespace(
        client=client, _run_on_tab=run_on_tab, check_camofox_configured=lambda: True,
        _fetch_snapshot=lambda session, offset=0: {
            "snapshot": f"Current window from {offset}" if snapshot is None else snapshot, "element_count": 0},
        browser_scroll=lambda direction, task_id=None: f"official {direction}", _SCROLL_REPEAT=5,
        policy=SimpleNamespace(navigation_policy_error=lambda url: (url, None), redact_output=lambda v: v),
        _dumps=json.dumps, _fail=lambda m: json.dumps({"success": False, "error": m}))
    plugin = _load()
    plugin._camofox = lambda: browser
    assert plugin.check_tabs_available() and plugin.check_tabs_available()  # wraps only once
    browser._with_tab = lambda task, body, read_only=False: browser._run_on_tab(
        client.session, body, read_only=read_only)

    def action(side_effect=lambda: None, read_only=False):
        def body(session):
            side_effect()
            seen.append(session["tab_id"])
            return json.dumps({"success": True})
        return json.loads(browser._run_on_tab(client.session, body, read_only=read_only))
    return plugin, client, action, seen


def test_popup_opened_by_hand_is_followed_and_reported():
    plugin, client, action, seen = _windows()
    assert "new_window" not in action()  # first look only records the known windows
    client.tabs.append({"tabId": "chat", "listItemId": "task_a", "url": "https://shop/message-us", "title": "Chat"})
    result = action(read_only=True)  # e.g. inspecting the chat opened by hand
    assert result["new_window"]["url"] == "https://shop/message-us"
    assert result["new_window"]["previous_tab_id"] == "opener"
    assert seen[-1] == "chat" and client.session["tab_id"] == "chat"
    assert "new_window" not in action()


def test_late_popup_never_receives_an_opener_action():
    plugin, client, action, seen = _windows()
    action(read_only=True)
    client.tabs.append({"tabId": "late", "listItemId": "task_a", "url": "https://ads.example/"})
    result = action()
    assert not result["success"] and result["new_window"]["previous_tab_id"] == "opener"
    assert seen == ["opener"]
    assert not action()["success"] and seen == ["opener"]
    assert action(read_only=True)["success"] and seen[-1] == "late"
    assert not action()["success"]  # unrelated read, still no snapshot
    assert plugin._camofox()._fetch_snapshot(client.session, 7)["snapshot"] == "Current window from 7"
    assert action()["success"]


def test_two_window_downloads_are_merged_even_after_failure():
    _env()
    for state in ("completed", "failed", "in_progress"):
        plugin, client, action, _ = _windows()
        action(read_only=True)
        get = client.get
        def files(path, params=None):
            if path.endswith("/downloads"):
                tab = path.split("/")[2]
                return {"downloads": [dict(id=tab, filename=tab+".pdf",
                                           state=state if tab=="opener" else "completed")]}
            return get(path, params)
        client.bodies = {"opener": b"first", "pop": b"second"}
        client.get = files
        result = action(lambda: client.tabs.append({"tabId": "pop", "listItemId": "task_a"}))
        assert [f["tab_id"] for f in result["downloads"]["files"]] == (
            ["opener", "pop"] if state=="completed" else ["pop"])
        if state == "failed":
            assert result["downloads"]["failed"][0]["filename"] == "opener.pdf"


def test_late_opener_capture_can_be_polled_from_popup():
    _env()
    plugin, client, action, _ = _windows()
    action(read_only=True)
    result = action(lambda: client.tabs.append({"tabId": "pop", "listItemId": "task_a"}))
    assert "downloads" not in result
    get = client.get
    client.get = lambda path, params=None: (
        {"downloads": [dict(id="late", filename="late.pdf", state="completed")]}
        if path == "/tabs/opener/downloads" else get(path, params))
    client.bodies["late"] = b"late"
    result = json.loads(plugin.handle_get_downloads({}))
    assert result["files"][0]["tab_id"] == "opener"
    assert client.session["tab_id"] == "pop"
    assert not json.loads(plugin.handle_get_downloads({}))["files"]


def test_popup_found_by_a_read_keeps_the_opener_polled():
    _env()
    plugin, client, action, _ = _windows()
    action(read_only=True)
    client.tabs.append({"tabId": "pop", "listItemId": "task_a"})
    assert action(read_only=True)["new_window"]["tab_id"] == "pop"
    get = client.get
    client.get = lambda path, params=None: (
        {"downloads": [dict(id="late", filename="late.pdf", state="completed")]}
        if path == "/tabs/opener/downloads" else get(path, params))
    client.bodies["late"] = b"late"
    assert json.loads(plugin.handle_get_downloads({}))["files"][0]["tab_id"] == "opener"


def test_blank_window_is_released_by_an_empty_snapshot():
    plugin, client, action, _ = _windows(snapshot="")
    action()
    action(lambda: client.tabs.append({"tabId": "pop", "listItemId": "task_a", "url": "about:blank"}))
    assert not action()["success"]
    plugin._camofox()._fetch_snapshot(client.session)
    assert action()["success"]


def test_current_pdf_of_a_new_window_needs_no_snapshot():
    _env()
    plugin, client, action, _ = _windows()
    action()
    action(lambda: client.tabs.append({"tabId": "pop", "listItemId": "task_a"}))
    assert json.loads(plugin.handle_get_downloads({"current_pdf": True}))["success"]
    assert client.calls == [("POST", "/tabs/pop/fetch-current-resource")]
    assert not action()["success"]  # acting on the page still does


def test_scroll_reports_the_download_and_window_of_any_step():
    _env()
    plugin, client, action, _ = _windows()
    action()
    post, client.bodies["d"] = client.post, b"x"

    def first_step(path, body):
        if not client.calls:
            client.downloads.append(dict(id="d", filename="late.pdf", state="completed"))
            client.tabs.append({"tabId": "pop", "listItemId": "task_a"})
        return post(path, body)
    client.post = first_step
    result = json.loads(plugin._camofox().browser_scroll("down"))
    assert result["scrolled"] == "down" and result["new_window"]["tab_id"] == "pop"
    assert result["downloads"]["files"][0]["filename"] == "late.pdf"
    assert client.calls == [("POST", "/tabs/opener/scroll")] * 5
    assert plugin._camofox().browser_scroll("left") == "official left"


def test_failed_transfer_is_replayed_only_on_request():
    _env()
    plugin, client, action, _ = _windows()
    client.downloads = [dict(id="d", filename="big.zip", state="completed")]
    requested = []

    def request(method, path, **kwargs):
        requested.append(path)
        raise ConnectionError("cut")
    client.request = request
    assert action()["downloads"]["failed"][0]["retryable"]
    assert "downloads" not in action() and len(requested) == 1
    assert json.loads(plugin.handle_get_downloads({}))["failed"] and len(requested) == 2


def test_opener_download_survives_popup():
    plugin, client, action, seen = _windows()
    action(read_only=True)
    get = client.get

    def files(path, params=None):
        if path == "/tabs/opener/downloads":
            return {"downloads": [{"id": "d", "filename": "file.pdf", "state": "in_progress"}]}
        return get(path, params)

    client.get = files
    result = action(lambda: client.tabs.append({"tabId": "pop", "listItemId": "task_a"}))
    assert result["downloads"]["in_progress"] == ["file.pdf"]
    assert result["new_window"]["tab_id"] == "pop" and seen[-1] == "opener"


def test_popup_opened_by_the_action_itself():
    plugin, client, action, seen = _windows()
    action()
    pop = {"tabId": "pop", "listItemId": "task_a", "url": "about:blank", "title": ""}
    result = action(lambda: client.tabs.append(pop))
    assert result["new_window"]["tab_id"] == "pop" and client.session["tab_id"] == "pop"
    assert seen[-1] == "opener"  # the click itself ran on the opener


def test_click_saves_its_download():
    plugin, client, action, _ = _windows()
    home = pathlib.Path(tempfile.mkdtemp(dir=os.environ["CAMOFOX_TEST_ROOT"]))
    os.environ["HERMES_HOME"] = str(home)
    os.environ.pop("TERMINAL_ENV", None)
    assert "downloads" not in action()
    client.bodies["d1"] = b"%PDF"

    def click():
        client.downloads.append({"id": "d1", "filename": "facture.pdf", "state": "completed"})
        client.downloads.append({"id": "d2", "filename": "carte.pdf", "state": "failed",
                                 "failure": "Permission denied", "url": "blob:https://af/x"})
    result = action(click)
    assert result["downloads"]["files"][0]["filename"] == "facture.pdf"
    assert (home / "cache" / "documents" / "facture.pdf").read_bytes() == b"%PDF"
    assert "JavaScript" in result["downloads"]["failed"][0]["hint"]
    assert "downloads" not in action()  # each download reported once
    client.downloads.append({"id": "d3", "filename": "x.pdf", "state": "completed"})
    assert "downloads" not in action(read_only=True)  # a snapshot does not collect


def test_tabs_list_switch_open_close():
    plugin, client, action, _ = _windows()
    listing = json.loads(plugin.handle_tabs({}))["tabs"]
    assert [t["tab_id"] for t in listing] == ["opener"]  # other sessions' tabs are not shown
    opened = json.loads(plugin.handle_tabs({"action": "open", "url": "https://shop/orders"}))
    assert opened["tab_id"] == "second" and client.session["tab_id"] == "second"
    snapshot = lambda: plugin._camofox()._fetch_snapshot(client.session)
    assert not action()["success"]  # refs of the previous tab must not act here
    snapshot()
    assert "new_window" not in action()  # its own new tab is not reported as a new window
    assert json.loads(plugin.handle_tabs({"action": "switch", "tab_id": "opener"}))["success"] is True
    assert client.session["tab_id"] == "opener" and ("POST", "/tabs/opener/activate") in client.calls
    assert not action()["success"]
    snapshot()
    json.loads(plugin.handle_tabs({"action": "switch", "tab_id": "opener"}))
    assert action()["success"]  # already there: nothing changed
    assert json.loads(plugin.handle_tabs({"action": "switch", "tab_id": "other"}))["success"] is False
    closed = json.loads(plugin.handle_tabs({"action": "close", "tab_id": "opener"}))
    assert closed["current_tab_id"] == "second" and not action()["success"]


def _reads(answers):
    """The plugin over a client that answers GET/POST by path suffix from ``answers``."""
    calls = []

    def answer(method, path, payload):
        calls.append((method, path, payload))
        value = next(v for k, v in answers.items() if path.endswith(k))
        return value(payload) if callable(value) else value

    session = {"tab_id": "t1", "user_id": "u1"}
    client = SimpleNamespace(
        tab_path=lambda s, suffix: f"/tabs/{s['tab_id']}/{suffix}", user_params=lambda s: {"userId": s["user_id"]},
        get=lambda path, params=None: answer("GET", path, params),
        post=lambda path, body, timeout=None: answer("POST", path, body))
    browser = SimpleNamespace(
        client=client, policy=SimpleNamespace(redact_output=lambda v: v, redact_text=lambda v: v,
                                              truncate_snapshot=lambda v, max_chars=None: v[:max_chars]),
        _with_tab=lambda task_id, body, read_only=False: body(session), _dumps=json.dumps,
        _fail=lambda m: json.dumps({"success": False, "error": m}),
        _snapshot_data=lambda s, offset=0: answer("GET", "/snapshot", None),
        _fetch_snapshot=lambda s, offset=0: {"snapshot": "- page", "element_count": 1, "next_offset": 9},
        browser_navigate=lambda url, task_id=None: json.dumps({"success": True, "url": url}))
    plugin = _load()
    plugin._camofox = lambda: browser
    return plugin, calls


def test_links_filter_and_paging():
    links = [{"text": f"Lien {i}", "url": f"https://x/{'facture' if i % 2 else 'page'}/{i}"} for i in range(10)]
    plugin, calls = _reads({"/links": lambda p: {"links": links[p["offset"]:p["offset"] + p["limit"]],
                                                 "pagination": {"total": len(links)}}})
    page = json.loads(plugin.handle_links({"limit": 4, "offset": 2}))
    assert [l["text"] for l in page["links"]] == ["Lien 2", "Lien 3", "Lien 4", "Lien 5"] and page["next_offset"] == 6
    found = json.loads(plugin.handle_links({"contains": "FACTURE", "limit": 2}))
    assert found["total"] == 5 and [l["text"] for l in found["links"]] == ["Lien 1", "Lien 3"]
    assert found["next_offset"] == 2
    assert "next_offset" not in json.loads(plugin.handle_links({"contains": "facture", "offset": 4}))


def test_tables_listing_then_rows():
    snapshot = {"structure": {"tables": [{"tableId": "pop", "headers": ["Pays", "Habitants"], "rowCount": 120,
                                          "rows": [["Inde", "1"], ["Chine", "2"], ["USA", "3"], ["X", "4"]]}]}}
    plugin, calls = _reads({"/snapshot": snapshot, "/rows": lambda p: {
        "fields": ["Pays", "Habitants"], "totalRows": 120, "offset": p["offset"], "rows": [["a", "b"]] * 50}})
    listing = json.loads(plugin.handle_table_rows({}))["tables"][0]
    assert listing["table_id"] == "pop" and listing["rows"] == 120 and len(listing["first_rows"]) == 3
    rows = json.loads(plugin.handle_table_rows({"table_id": "pop", "offset": 50}))
    assert rows["next_offset"] == 100 and calls[-1][1] == "/tabs/t1/tables/pop/rows"
    assert "next_offset" not in json.loads(plugin.handle_table_rows({"table_id": "pop", "offset": 100}))


def test_extract_builds_schema_from_refs():
    plugin, calls = _reads({"/snapshot": {}, "/extract": {"ok": True, "data": {"prix": "12 €"}}})
    assert json.loads(plugin.handle_extract({"fields": {"prix": "@e12"}}))["data"] == {"prix": "12 €"}
    schema = calls[-1][2]["schema"]
    assert schema["properties"]["prix"]["x-ref"] == "e12" and calls[0][1] == "/snapshot"  # refs refreshed first
    assert json.loads(plugin.handle_extract({"fields": {}}))["success"] is False


def test_actionables_keep_only_useful_keys():
    plugin, _ = _reads({"/actionables": {"url": "u", "actionables": [
        {"ref": "e1", "label": "OK", "role": "button", "href": "", "disabled": False, "visible": True},
        {"ref": "e2", "label": "caché", "role": "link", "visible": False}],
        "inputs": [{"ref": "e3", "label": "Nom", "inputType": "text", "state": {"visible": True, "readOnly": False}}]}})
    out = json.loads(plugin.handle_actionables({}))
    assert out["actionables"] == [{"ref": "e1", "role": "button", "label": "OK"}]
    assert out["inputs"] == [{"ref": "e3", "label": "Nom", "type": "text"}]


def test_click_css_clicks_only_a_single_uncovered_match():
    plugin, client, *_ = _env()
    plugin._camofox()._tab_gone = lambda e: False
    posted, found = [], {}

    def post(path, body):
        posted.append((path.rsplit("/", 1)[1], body))
        return {"result": found} if path.endswith("/evaluate") else {"ok": True, "url": "u"}
    client.post = post

    def click(result, **args):
        posted.clear(), found.clear(), found.update(result)
        return json.loads(plugin.handle_click_css(args)), [p[0] for p in posted]
    out, calls = click({"count": 1, "element": "<div id=send>"}, selector="#send")
    assert out["success"] and out["clicked"] == "<div id=send>" and calls == ["evaluate", "click"]
    assert '("#send", "", 0, ' in posted[0][1]["expression"]
    out, calls = click({"count": 2, "candidates": ["<a>", "<b>"]}, text="Suivant")
    assert not out["success"] and out["candidates"] == ["<a>", "<b>"] and calls == ["evaluate"]
    out, calls = click({"count": 0, "candidates": []}, selector="#nope")
    assert not out["success"] and calls == ["evaluate"], "no click: the server would destroy the tab after 30 s"
    out, calls = click({"count": 1, "covered_by": "<div id=banner>"}, selector="#send")
    assert not out["success"] and "banner" in out["error"] and calls == ["evaluate"]
    assert not click({}, selector=" ")[0]["success"]


def test_wait_then_snapshot():
    plugin, calls = _reads({"/wait": {"ok": True, "ready": True}})
    out = json.loads(plugin.handle_wait({"timeout_s": 500, "dismiss_consent": True}))
    assert out["ready"] and out["snapshot"] == "- page" and out["element_count"] == 1 and out["next_offset"] == 9
    assert calls[0][2] == {"userId": "u1", "timeout": 60000, "dismissConsent": True}


def test_wait_selectors_and_legacy_server():
    plugin, calls = _reads({"/wait": lambda body: {**body, "ready": True}})
    for state in ("visible", "hidden", "attached", "detached"):
        out = json.loads(plugin.handle_wait({"selector": "#order", "state": state}))
        assert out["ready"] and out["snapshot"] == "- page"
        assert calls[-1][2]["selector"] == "#order" and calls[-1][2]["state"] == state
    for invalid in [{"selector": "  "}, {"state": "hidden"}, {"selector": "#a", "state": "invalid"}]:
        assert not json.loads(plugin.handle_wait(invalid))["success"]
    assert len(calls) == 4
    old, _ = _reads({"/wait": {"ready": True}})
    assert not json.loads(old.handle_wait({"selector": "#order"}))["success"]


def test_wait_selector_timeout_does_not_retry():
    import requests
    def timeout(body):
        response = requests.Response()
        response.status_code = 408
        response._content = b'{"code":"selector_timeout","tabKept":true}'
        raise requests.HTTPError(response=response)
    plugin, calls = _reads({"/wait": timeout})
    out = json.loads(plugin.handle_wait({"selector": "#order"}))
    assert not out["ready"] and not out["success"] and out["tab_kept"] and len(calls) == 1


def test_search_builds_site_url():
    plugin, _ = _reads({})
    out = json.loads(plugin.handle_search({"site": "amazon", "query": "pile AA & AAA"}))
    assert out["url"] == "https://www.amazon.fr/s?k=pile%20AA%20%26%20AAA"
    assert json.loads(plugin.handle_search({"site": "ebay", "query": "x"}))["success"] is False


def test_transcript_prefers_ytdlp_over_page_fallback():
    answers = {"fr": {"status": "ok", "transcript": "Also hier", "video_title": "", "language": "fr"},
               "en": {"status": "ok", "transcript": "All right", "video_title": "Zoo", "language": "en"}}
    plugin, _ = _reads({"/youtube/transcript": lambda b: answers[b["languages"][0]]})
    out = json.loads(plugin.handle_youtube_transcript({"url": "https://youtu.be/jNQXAC9IVRw"}))
    assert out["transcript"] == "All right" and out["language"] == "en"
    answers["en"] = {"status": "error", "message": "none"}
    out = json.loads(plugin.handle_youtube_transcript({"url": "https://youtu.be/jNQXAC9IVRw"}))
    assert out["transcript"] == "Also hier" and out["language"] == "unknown" and "note" in out
    answers["fr"] = answers["en"]
    assert json.loads(plugin.handle_youtube_transcript({"url": "https://youtu.be/x"}))["success"] is False


def _server_window(yaml, offset=0, budget=80000 - 5000 - 200, tail=5000):
    """Python copy of camofox-browser lib/snapshot.js windowSnapshot."""
    units = yaml.encode("utf-16-le")
    total, cut = len(units) // 2, lambda a, b=None: units[2 * a:None if b is None else 2 * b].decode("utf-16-le", "surrogatepass")
    if total <= 80000:
        return {"snapshot": yaml, "truncated": False, "totalChars": total}
    offset = min(max(0, offset), total - tail)
    end = offset + budget
    more = end < total - tail
    marker = f"\n[... truncated at char {end} of {total}. ...]\n" if more else "\n"
    return {"snapshot": cut(offset, end) + marker + cut(total - tail), "truncated": True, "totalChars": total,
            "hasMore": more, "nextOffset": end if more else None}


def test_whole_snapshot_rebuilds_every_page():
    plugin = _load()
    for size in (500, 80001, 146224, 155000, 154800, 300000):
        yaml = "".join(f"- line {i} [e{i}]\n" for i in range(size // 10))[:size]
        assert plugin._whole_snapshot(lambda o: _server_window(yaml, o))["snapshot"] == yaml, size
    for pad in range(2):  # an emoji is two units on the server, and a page may end between them
        yaml = "x" * pad + "😀" * 100000 + "\n- fin"
        assert plugin._whole_snapshot(lambda o: _server_window(yaml, o))["snapshot"] == yaml
    broken = lambda o: {**_server_window("x" * 200000, o), "totalChars": 1}  # unexpected server shape
    assert plugin._whole_snapshot(broken)["truncated"] is True  # first page kept, never a wrong tree


def test_snapshot_wrapper_keeps_continuation_offsets():
    plugin, yaml = _load(), "".join(f"- line {i} [e{i}]\n" for i in range(20000))
    browser = SimpleNamespace(_snapshot_data=lambda session, offset=0: _server_window(yaml, offset))
    plugin._install_whole_snapshot(browser)
    assert browser._snapshot_data({})["snapshot"] == yaml
    assert browser._snapshot_data({}, 80000) == _server_window(yaml, 80000)  # the caller's own window, untouched


def _http_login(origin="https://site.test", page="https://site.test/x", answer=None, **args):
    """Run browser_http_login on the real browser_vault guards, with a stand-in vault item and page."""
    from contextlib import nullcontext
    from unittest.mock import patch
    from tools import browser_vault_tool as vault
    plugin, *_ = _env()
    scripts, opened = [], []

    def evaluate(task_id, expression, *, secret):
        if not secret:
            return page
        scripts.append(expression)
        return answer

    meta = SimpleNamespace(id="v1", kind="login", origin=origin, allowed_origins=(), identifier="ami")
    item = SimpleNamespace(get_meta=lambda h: meta if h == "v1" else None, resolve_password=lambda h: 'p"w-secret',
                           fill_context=nullcontext, display_name="local")
    tab = SimpleNamespace(name="camofox", evaluate=evaluate)
    browser = plugin._camofox()
    browser.browser_navigate = lambda url, task_id=None: opened.append(url) or json.dumps({"success": True, "url": url})
    with (patch("agent.vault_backends.backend_for_handle", lambda h: item), patch.object(vault, "_page_backend", lambda t: tab),
          patch.object(vault, "snapshot_refusal", lambda *a: None), patch.object(vault, "_fenced_page_op", lambda t, fn: fn())):
        raw = plugin.handle_http_login({"handle": "v1", **args})
    assert "p\\\"w-secret" not in raw and 'p"w-secret' not in raw
    return json.loads(raw), scripts, opened


def test_http_login_sends_the_login_then_opens_the_page():
    url = "https://site.test/in?w=f"
    result, scripts, opened = _http_login(url=url, answer={"url": url, "before": 401, "after": 200, "scheme": "Digest"})
    assert result["success"] and opened == [url] and len(scripts) == 1
    assert json.dumps('p"w-secret') in scripts[0] and '"ami"' in scripts[0]


def test_http_login_refusals():
    result, scripts, opened = _http_login(page="https://other.test/")
    assert result["error_type"] == "origin_mismatch" and not scripts and not opened  # password never left the vault
    result, _, opened = _http_login(answer={"url": "u", "before": 401, "after": 401, "scheme": "Basic"})
    assert result["error_type"] == "login_rejected" and not opened
    for answer in ({"url": "u", "before": 200}, {"moved": True}, {"url": "u", "before": 401, "after": 500}):
        result, _, opened = _http_login(answer=answer)
        assert not result["success"] and not opened


class StreamResponse:
    def __init__(self, chunks):
        self.chunks, self.closed = chunks, False

    @property
    def content(self):
        raise AssertionError("Streaming transfer must not materialize response.content")

    def iter_content(self, chunk_size):
        yield from self.chunks

    def close(self):
        self.closed = True


def _request_stream(self, method, path, *, params, stream, timeout):
    assert method == "get" and stream is True and timeout == (15, 120)
    return StreamResponse([self.get_raw(path, params).content])


FakeClient.request = _request_stream
FakeTabsClient.request = _request_stream


def test_streamed_200_mib_capture_never_materializes_response_content():
    plugin, client, _, _, documents = _env()
    chunk = b"x" * (1024 * 1024)
    digest = hashlib.sha256()
    for _ in range(200):
        digest.update(chunk)
    expected = digest.hexdigest()
    client.downloads = [{"id": "large", "filename": "large.bin", "state": "completed",
                         "bytes": 200 * len(chunk), "sha256": expected}]
    response = StreamResponse(chunk for _ in range(200))
    client.request = lambda *args, **kwargs: response
    result = json.loads(plugin.handle_get_downloads({}))
    assert result["success"] and response.closed
    actual = result["files"][0]
    assert actual["bytes"] == 200 * len(chunk) and actual["sha256"] == expected
    assert actual["delivery_state"] == "not_attempted"
    target = documents / "large.bin"
    assert target.stat().st_size == 200 * len(chunk)
    assert target.stat().st_mode & 0o777 == 0o600


def test_streamed_corruption_is_rejected_and_partial_file_removed():
    plugin, client, _, _, documents = _env()
    client.downloads = [{"id": "bad", "filename": "bad.bin", "state": "completed", "bytes": 6,
                         "sha256": hashlib.sha256(b"correct").hexdigest()}]
    response = StreamResponse([b"wrong!"])
    client.request = lambda *args, **kwargs: response
    result = json.loads(plugin.handle_get_downloads({}))
    assert not result["success"] and response.closed and not list(documents.iterdir())
    assert "capture metadata" in result["error"]


def test_streamed_limit_and_network_failure_remove_partial_files():
    for failure in [False, True]:
        plugin, client, _, _, documents = _env()
        client.downloads = [{"id": "limited", "filename": "limited.bin", "state": "completed"}]
        def chunks():
            yield b"abcd"
            if failure:
                raise ConnectionError("Synthetic interrupted stream")
            yield b"efgh"
        response = StreamResponse(chunks())
        client.request = lambda *args, **kwargs: response
        with patch.dict(os.environ, {"CAMOFOX_MAX_DOWNLOAD_ARTIFACT_BYTES": "6"}):
            result = json.loads(plugin.handle_get_downloads({}))
        assert not result["success"] and response.closed and not list(documents.iterdir())


def test_inline_aggregate_budget_skip_is_retried_for_only_the_omitted_capture():
    import base64
    import requests
    plugin, client, _, _, documents = _env()
    payloads={"one":b"first", "two":b"second"}
    items=[{"id":key,"filename":key+".bin","state":"completed","bytes":len(value),
            "sha256":hashlib.sha256(value).hexdigest()} for key,value in payloads.items()]
    calls=[]
    def get(path,params=None):
        params=params or {}
        calls.append(params)
        if not params.get("includeData"):
            return {"downloads":items}
        if params.get("downloadId"):
            assert params["downloadId"]=="two"
            return {"downloads":[{**items[1],"dataBase64":base64.b64encode(payloads["two"]).decode()}]}
        return {"downloads":[{**items[0],"dataBase64":base64.b64encode(payloads["one"]).decode()},
                             {**items[1],"dataSkipped":"max_bytes_exceeded"}]}
    def missing(*args,**kwargs):
        response=requests.Response()
        response.status_code=404
        raise requests.HTTPError("Synthetic unavailable binary route",response=response)
    client.get=get
    client.get_raw=missing
    result=json.loads(plugin.handle_get_downloads({}))
    assert result["success"] and len(result["files"])==2
    assert (documents/"one.bin").read_bytes()==payloads["one"]
    assert (documents/"two.bin").read_bytes()==payloads["two"]
    assert len([call for call in calls if call.get("includeData")])==2


def test_popup_transfer_failure_is_reported_then_retried_without_replaying_successes():
    _, _, _, _, documents = _env()
    plugin, client, action, _ = _windows()
    action(read_only=True)
    original_get = client.get
    requested = []
    def get(path, params=None):
        if not path.endswith("/downloads"):
            return original_get(path, params)
        tab = path.split("/")[2]
        return {"downloads": [dict(id=tab, filename=tab+".epub", state="completed")]}
    def request(method, path, **kwargs):
        tab = path.split("/")[2]
        requested.append(tab)
        if tab == "opener" and requested.count(tab) == 1:
            raise ConnectionError("broken https://example.test/secret?signature=hidden")
        return StreamResponse([tab.encode()])
    client.get, client.request = get, request
    result = action(lambda: client.tabs.append({"tabId": "pop", "listItemId": "task_a"}))["downloads"]
    assert [f["filename"] for f in result["files"]] == ["pop.epub"]
    assert result["failed"][0]["tab_id"] == "opener"
    assert result["failed"][0]["stage"] == "transfer" and "secret" not in json.dumps(result)
    assert result["failed"][0]["capture_state"] == "completed"
    assert result["failed"][0]["retryable"]
    assert client.session["tab_id"] == "pop"
    retry = json.loads(plugin.handle_get_downloads({}))
    assert [f["filename"] for f in retry["files"]] == ["opener.epub"]
    assert json.loads(plugin.handle_get_downloads({}))["files"] == []
    assert requested == ["opener", "pop", "opener"]
    assert sorted(p.name for p in documents.iterdir()) == ["opener.epub", "pop.epub"]


def test_opener_binary_404_over_inline_limit_is_visible_from_popup():
    from requests import HTTPError, Response
    _env()
    plugin, client, action, _ = _windows()
    action(read_only=True)
    original_get = client.get
    def get(path, params=None):
        assert not (params or {}).get("includeData")
        if path == "/tabs/opener/downloads":
            return {"downloads": [dict(id="book", filename="book.epub", state="completed", bytes=21 * 1024**2)]}
        return original_get(path, params)
    def request(*args, **kwargs):
        response = Response()
        response.status_code = 404
        raise HTTPError("https://example.test/secret", response=response)
    client.get, client.request = get, request
    automatic = action(lambda: client.tabs.append({"tabId": "pop", "listItemId": "task_a"}))["downloads"]
    explicit = json.loads(plugin.handle_get_downloads({}))
    for result in (automatic, explicit):
        assert result["success"] is False and "inline limit" in result["error"]
        assert result["failed"][0]["tab_id"] == "opener" and "secret" not in json.dumps(result)
        assert "No new download" not in json.dumps(result)


def test_failed_listing_on_automatic_click_preserves_stage_and_tab():
    _env()
    plugin, client, action, _ = _windows()
    get = client.get
    def fail_listing(path, params=None):
        if path.endswith("/downloads"):
            raise TimeoutError("private URL")
        return get(path, params)
    client.get = fail_listing
    result = action()["downloads"]
    assert not result["success"] and result["failed"][0]["stage"] == "listing"
    assert result["failed"][0]["tab_id"] == "opener" and "private URL" not in json.dumps(result)


def test_403_remains_visible_without_retry_or_inline_fallback():
    plugin, client, _, _ = _completed_inline_download(status=403)
    result = json.loads(plugin.handle_get_downloads({}))
    assert not result["success"] and "HTTP 403" in result["error"]
    assert not result["failed"][0]["retryable"]
    assert not json.loads(plugin.handle_get_downloads({})).get("failed")
    assert not any(params.get("includeData") for _, _, params in client.calls)


def test_server_limits_are_reported_and_smaller_collector_limit_prevents_transfer():
    plugin, client, _, _, documents = _env()
    advertised = {"artifactBytes": 1000, "cacheBytes": 4000, "inlineBytes": 12}
    client.get = lambda *a, **k: {"limits": {**advertised, "other": "private"},
                                 "downloads": [dict(id="large", filename="book", state="completed", bytes=201)]}
    with patch.dict(os.environ, {"CAMOFOX_MAX_DOWNLOAD_ARTIFACT_BYTES": "200"}), patch.object(client, "request") as fetch:
        result = json.loads(plugin.handle_get_downloads({}))
        fetch.assert_not_called()
    assert not result["success"] and not list(documents.iterdir())
    assert result["limits"] == {**advertised, "collectorArtifactBytes": 200}
    assert "limit" in result["error"]
    assert not result["failed"][0]["retryable"]


def test_current_pdf_does_not_trigger_a_second_poll_in_window_wrapper():
    _env()
    plugin, client, action, _ = _windows()
    action(read_only=True)
    original_get = client.get
    polls = []
    def get(path, params=None):
        if path.endswith("/downloads"):
            polls.append(path)
            return {"downloads": [dict(id="pdf", filename="book.pdf", state="completed")]}
        return original_get(path, params)
    client.get = get
    client.bodies["pdf"] = b"%PDF-test"
    result = json.loads(plugin.handle_get_downloads({"current_pdf": True}))
    assert result["files"][0]["filename"] == "book.pdf" and len(polls) == 1
    assert client.calls == [("POST", "/tabs/opener/fetch-current-resource")]


def test_unicode_titles_fit_filesystem_and_preserve_extensions():
    plugin, client, _, _, documents = _env()
    client.downloads = [dict(id=str(n), filename="e\u0301"+"📚"*160+".epub", state="completed") for n in range(2)]
    client.bodies = {"0": b"first", "1": b"second"}
    result = json.loads(plugin.handle_get_downloads({}))
    assert len(result["files"]) == len(list(documents.iterdir())) == 2
    for file in result["files"]:
        assert file["filename"].startswith("é") and file["filename"].endswith(".epub")
        assert len(file["filename"].encode()) <= 255


def test_parallel_polls_commit_one_copy():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    plugin, client, _, _, documents = _env()
    client.downloads = [dict(id="book", filename="book.epub", state="completed")]
    client.bodies["book"] = b"book"
    barrier = Barrier(2, timeout=5)
    def poll():
        barrier.wait()
        return json.loads(plugin.handle_get_downloads({}))
    with ThreadPoolExecutor(max_workers=2) as pool, patch.object(client, "request", wraps=client.request) as fetch:
        results = [job.result(timeout=10) for job in (pool.submit(poll), pool.submit(poll))]
        fetch.assert_called_once()
    assert sum(len(result["files"]) for result in results) == len(list(documents.iterdir())) == 1


def _isolated_test(fn):
    @functools.wraps(fn)
    def run():
        previous = dict(os.environ)
        with tempfile.TemporaryDirectory(prefix="camofox-tests-") as temporary:
            try:
                os.environ["CAMOFOX_TEST_ROOT"] = temporary
                fn()
            finally:
                os.environ.clear()
                os.environ.update(previous)
    return run


for _name, _function in list(globals().items()):
    if _name.startswith("test_") and callable(_function):
        globals()[_name] = _isolated_test(_function)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
