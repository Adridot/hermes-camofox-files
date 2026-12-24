"""camofox-files against a stand-in for the camofox plugin. Run from a Hermes checkout's Python:
``python tests/test_camofox_files.py`` (with hermes-agent on sys.path) or ``pytest tests``."""

import importlib.util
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
    home = pathlib.Path(tempfile.mkdtemp())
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


def _windows():
    client, seen = FakeTabsClient(), []

    def run_on_tab(session, body, read_only=False):
        return body(session)

    browser = SimpleNamespace(
        client=client, _run_on_tab=run_on_tab, check_camofox_configured=lambda: True,
        policy=SimpleNamespace(navigation_policy_error=lambda url: (url, None), redact_output=lambda v: v),
        _dumps=json.dumps, _fail=lambda m: json.dumps({"success": False, "error": m}))
    plugin = _load()
    plugin._camofox = lambda: browser
    assert plugin.check_tabs_available() and plugin.check_tabs_available()  # wraps only once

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
    result = action()  # e.g. the chat the user opened on the screen while the agent waited
    assert result["new_window"]["url"] == "https://shop/message-us"
    assert result["new_window"]["previous_tab_id"] == "opener"
    assert seen[-1] == "chat" and client.session["tab_id"] == "chat"
    assert "new_window" not in action()


def test_popup_opened_by_the_action_itself():
    plugin, client, action, seen = _windows()
    action()
    pop = {"tabId": "pop", "listItemId": "task_a", "url": "about:blank", "title": ""}
    result = action(lambda: client.tabs.append(pop))
    assert result["new_window"]["tab_id"] == "pop" and client.session["tab_id"] == "pop"
    assert seen[-1] == "opener"  # the click itself ran on the opener


def test_click_saves_its_download():
    plugin, client, action, _ = _windows()
    home = pathlib.Path(tempfile.mkdtemp())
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
    assert "new_window" not in action()  # its own new tab is not reported as a new window
    assert json.loads(plugin.handle_tabs({"action": "switch", "tab_id": "opener"}))["success"] is True
    assert client.session["tab_id"] == "opener" and ("POST", "/tabs/opener/activate") in client.calls
    assert json.loads(plugin.handle_tabs({"action": "switch", "tab_id": "other"}))["success"] is False
    closed = json.loads(plugin.handle_tabs({"action": "close", "tab_id": "opener"}))
    assert closed["current_tab_id"] == "second"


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
        _snapshot_data=lambda s: answer("GET", "/snapshot", None), _fetch_snapshot=lambda s: ("- page", 1),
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
    assert out["ready"] and out["snapshot"] == "- page"
    assert calls[0][2] == {"userId": "u1", "timeout": 60000, "dismissConsent": True}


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
    total = len(yaml)
    if total <= 80000:
        return {"snapshot": yaml, "truncated": False, "totalChars": total}
    offset = min(max(0, offset), total - tail)
    end = offset + budget
    more = end < total - tail
    marker = f"\n[... truncated at char {end} of {total}. ...]\n" if more else "\n"
    return {"snapshot": yaml[offset:end] + marker + yaml[-tail:], "truncated": True, "totalChars": total,
            "hasMore": more, "nextOffset": end if more else None}


def test_whole_snapshot_rebuilds_every_page():
    plugin = _load()
    for size in (500, 80001, 146224, 155000, 154800, 300000):
        yaml = "".join(f"- line {i} [e{i}]\n" for i in range(size // 10))[:size]
        assert plugin._whole_snapshot(lambda o: _server_window(yaml, o))["snapshot"] == yaml, size
    broken = lambda o: {**_server_window("x" * 200000, o), "totalChars": 1}  # unexpected server shape
    assert plugin._whole_snapshot(broken)["truncated"] is True  # first page kept, never a wrong tree


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
