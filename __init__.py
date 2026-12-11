"""File upload and download on the official Camofox plugin's tab (camofox-browser >= 1.19.0), and its
windows: popups followed, browser_tabs to list, switch, open and close.

The tools run on the Camofox session of the current task, through the camofox plugin's own tab helpers,
and stand down if a camofox release ever registers tools of the same name."""

import json
import os
import re
import shutil
import time
import uuid
from importlib import import_module
from urllib.parse import quote

from tools.registry import registry

_STAGING_PREFIX = "hermes-upload-"
_STAGING_TTL_S = 24 * 3600
_UNSAFE_FILENAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_INACTIVE = '{"success": false, "error": "The camofox plugin is not active."}'

BROWSER_UPLOAD_FILE = {
    "name": "browser_upload_file",
    "description": "Attach a file to a file-upload field on the current page, then submit the form as usual with browser_click. Without 'ref' the page's file input is used; give 'ref' when a button or drop zone opens the file picker. The file must be under the Hermes cache (received attachments, generated files: cache/documents, cache/images, ...). Requires browser_navigate first.",
    "parameters": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Path of the file to attach, as your file tools see it (e.g. a received attachment under cache/documents)",
            },
            "ref": {
                "type": "string",
                "description": "Optional. The element from the snapshot that opens the file picker (e.g. '@e7')",
            },
        },
        "required": ["path"],
    },
}

BROWSER_GET_DOWNLOADS = {
    "name": "browser_get_downloads",
    "description": "A download started by browser_click is saved by the click itself (its result carries 'downloads'). Call this for a download still in progress, or with current_pdf for a PDF the tab displays. Saves the files the current tab downloaded into the Hermes document cache and return their paths, which you can read or share with the user by including MEDIA:<path> in your response. Each download is returned once. Set 'current_pdf' when a PDF is displayed in the tab instead of being downloaded. Requires browser_navigate first.",
    "parameters": {
        "type": "object",
        "properties": {
            "current_pdf": {
                "type": "boolean",
                "description": "Also save the PDF the tab is displaying (default false)",
            },
        },
        "required": [],
    },
}


def _camofox():
    """The camofox plugin's tools module, or None when browser_navigate is not served by it."""
    entry = registry.get_entry("browser_navigate")
    if entry is None or entry.toolset != "camofox":
        return None
    return import_module(entry.handler.__module__)


def _uploads_dirs(client) -> tuple[str, str]:
    """``(hermes_side, server_side)`` of the folder the server reads uploads from (its
    ``CAMOFOX_UPLOADS_DIR``); ``("", "")`` while ``browser.camofox.uploads_dir`` is unset."""
    cfg = client.get_camofox_config()
    local = str(cfg.get("uploads_dir") or "").strip()
    if not local:
        return "", ""
    local = os.path.normpath(os.path.expanduser(local))
    return local, str(cfg.get("server_uploads_dir") or "").strip() or local


def _upload_source(path: str, uploads_dir: str) -> str:
    """Host path of a file the agent may attach: one under a Hermes cache dir or the uploads dir.
    Anything else is refused, so a page cannot talk the agent into sending ``.env`` or ``~/.ssh``."""
    from tools.credential_files import from_agent_visible_cache_path, get_cache_directory_mounts
    host = os.path.realpath(from_agent_visible_cache_path(os.path.expanduser(path)))
    roots = [m["host_path"] for m in get_cache_directory_mounts()] + [uploads_dir]
    if not any(host.startswith(os.path.realpath(root) + os.sep) for root in roots):
        raise ValueError("path must be a file under the Hermes cache (cache/documents, cache/images, ...) "
                         "or browser.camofox.uploads_dir")
    if not os.path.isfile(host):
        raise FileNotFoundError(f"File not found: {path}")
    return host


def _stage_upload(host_path: str, uploads_dir: str) -> str:
    """The file's path relative to the uploads dir, copied into a fresh ``hermes-upload-<id>/`` subdir
    when it lives elsewhere. Copies are kept 24 h: the page may read the file only when the form is sent."""
    real_dir = os.path.realpath(uploads_dir)
    if not os.path.isdir(real_dir):
        raise FileNotFoundError(f"browser.camofox.uploads_dir does not exist: {uploads_dir}")
    if host_path.startswith(real_dir + os.sep):
        return os.path.relpath(host_path, real_dir)
    now = time.time()
    for entry in os.scandir(real_dir):
        if (entry.name.startswith(_STAGING_PREFIX) and entry.is_dir(follow_symlinks=False)
                and now - entry.stat(follow_symlinks=False).st_mtime > _STAGING_TTL_S):
            shutil.rmtree(entry.path, ignore_errors=True)
    staging = os.path.join(real_dir, _STAGING_PREFIX + uuid.uuid4().hex[:12])
    os.mkdir(staging)
    target = os.path.join(staging, os.path.basename(host_path))
    shutil.copyfile(host_path, target)
    return os.path.relpath(target, real_dir)


def _save_download(filename, content: bytes) -> str:
    """Write a download under ``cache/documents`` without overwriting; return the agent-visible path."""
    from hermes_constants import get_hermes_dir
    from tools.credential_files import to_agent_visible_cache_path
    folder = get_hermes_dir("cache/documents", "document_cache")
    folder.mkdir(parents=True, exist_ok=True)
    name = _UNSAFE_FILENAME.sub("_", str(filename or "")).strip().lstrip(".")[:200] or "download"
    stem, ext = os.path.splitext(name)
    for candidate in (name, f"{stem}-{uuid.uuid4().hex[:8]}{ext}"):
        try:
            with open(folder / candidate, "xb") as fh:
                fh.write(content)
            return to_agent_visible_cache_path(str(folder / candidate))
        except FileExistsError:
            continue
    raise FileExistsError(f"could not pick a free name for {name}")


def check_upload_available() -> bool:
    browser = _camofox()
    return bool(browser and browser.check_camofox_configured() and _uploads_dirs(browser.client)[0])


def check_downloads_available() -> bool:
    browser = _camofox()
    return bool(browser and browser.check_camofox_configured())


def handle_upload_file(args, **kwargs):
    browser = _camofox()
    if browser is None:
        return _INACTIVE
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        return browser._fail("A file path is required.")
    local_dir, server_dir = _uploads_dirs(browser.client)
    if not local_dir:
        return browser._fail("File upload is off: set browser.camofox.uploads_dir to the folder the Camofox "
                             "server reads uploads from (its CAMOFOX_UPLOADS_DIR).")

    def upload(session):
        relative = _stage_upload(_upload_source(path, local_dir), local_dir)
        body = {"userId": session["user_id"], "path": server_dir.rstrip("/") + "/" + relative.replace(os.sep, "/")}
        if args.get("ref"):
            body["ref"] = str(args["ref"]).lstrip("@")
        data = browser.client.post(browser.client.tab_path(session, "upload"), body)
        if data.get("ok") is False or data.get("success") is False:
            return browser._fail(data.get("error") or "Camofox could not attach the file.")
        return browser._dumps({"success": True, "uploaded": os.path.basename(path), "via": data.get("via", "")})

    return browser._with_tab(kwargs.get("task_id"), upload)


def _collect_downloads(browser, session) -> dict:
    """Save this tab's new completed downloads (each once: the server keeps one 15 min) and report the rest."""
    client = browser.client
    listed = client.get(client.tab_path(session, "downloads"), params=client.user_params(session))
    seen = session.setdefault("saved_downloads", set())
    files, pending, failed = [], [], []
    for item in listed.get("downloads") or []:
        download_id = str(item.get("id") or "")
        if not download_id or download_id in seen:
            continue
        filename = item.get("filename") or item.get("suggestedFilename") or ""
        if item.get("failure") or item.get("state") == "failed":
            seen.add(download_id)
            entry = {"filename": filename, "error": str(item.get("failure") or "failed")}
            if str(item.get("url", "")).startswith("blob:"):
                # camofox-browser 1.19 reads blob: downloads with page.evaluate, which Camoufox's isolated
                # world refuses ("Permission denied to access property constructor"), e.g. Air France 09/12/2026.
                entry["hint"] = ("The site built this file inside the page and Camofox cannot read it back. Do not "
                                 "retry with JavaScript. Look for a direct link or an e-mail copy, or hand over "
                                 "with demande_ecran so the user downloads it.")
            failed.append(entry)
        elif item.get("state") == "completed":
            resp = client.get_raw(client.tab_path(session, f"downloads/{quote(download_id, safe='')}/content"),
                                  params=client.user_params(session))
            saved = _save_download(filename, resp.content)
            seen.add(download_id)
            files.append({"path": saved, "filename": os.path.basename(saved), "bytes": len(resp.content),
                          "mime_type": item.get("mimeType", ""), "url": item.get("url", "")})
        else:
            pending.append(filename)
    result = {"success": True, "files": browser.policy.redact_output(files)}
    if pending:
        result["in_progress"] = pending
        result["note"] = "Some downloads are still running: call browser_get_downloads again shortly."
    if failed:
        result["failed"] = failed
    return result


def handle_get_downloads(args, **kwargs):
    browser = _camofox()
    if browser is None:
        return _INACTIVE
    client, current_pdf = browser.client, str(args.get("current_pdf")).lower() == "true"

    def body(session):
        if current_pdf:
            client.post(client.tab_path(session, "fetch-current-resource"), {"userId": session["user_id"]})
        result = _collect_downloads(browser, session)
        if not (result["files"] or result.get("in_progress") or result.get("failed")):
            result["note"] = ("No new download on this tab. Click the download link or button first, or pass "
                              "current_pdf=true when the PDF is displayed in the tab.")
        return browser._dumps(result)

    return browser._with_tab(kwargs.get("task_id"), body, read_only=not current_pdf)


BROWSER_TABS = {
    "name": "browser_tabs",
    "description": "Windows and tabs of your browser session. A popup or a link that opens a new window (customer-service chat, message, sign-in) is followed automatically: the tool result then carries 'new_window'. action=list shows every open window; switch goes back to one (it also comes to the front on the user's screen); open loads a URL in a second tab WITHOUT leaving the current page, so a live chat or a half-filled form stays open while you check something else; close closes one you no longer need.",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "switch", "open", "close"], "description": "Default list."},
            "tab_id": {"type": "string", "description": "For switch and close: a tab_id from action=list."},
            "url": {"type": "string", "description": "For open: the URL to load in the new tab."},
        },
        "required": [],
    },
}


def _session_tabs(client, session) -> list:
    """This session's windows. The server registers a popup under its opener's session key."""
    tabs = client.get("/tabs", params=client.user_params(session)).get("tabs", [])
    return [t for t in tabs if isinstance(t, dict) and t.get("tabId") and t.get("listItemId") == session.get("session_key")]


def _follow_new_window(client, session):
    """A window this session has not seen yet becomes the current tab, as a browser brings it to the
    front; ``None`` when there is none. The first look of a session only records the known windows."""
    try:
        tabs = _session_tabs(client, session)
    except Exception:
        return None
    known, session["known_tabs"] = session.get("known_tabs"), {t["tabId"] for t in tabs}
    new = [t for t in tabs if known is not None and t["tabId"] not in known and t["tabId"] != session["tab_id"]]
    if not new:
        return None
    tab, previous = new[-1], session["tab_id"]
    session["tab_id"] = tab["tabId"]
    return {"tab_id": tab["tabId"], "url": tab.get("url", ""), "title": tab.get("title", ""),
            "previous_tab_id": previous,
            "note": "A new window opened and is now the current tab. Call browser_snapshot before clicking; "
                    "browser_tabs action=switch with previous_tab_id goes back."}


def _install_window_follow(browser) -> None:
    """Wrap the camofox plugin's ``_run_on_tab`` (every tab action and JS evaluation goes through it) so
    each call first and last looks for a new window, and an action that started a download returns the
    saved file under 'downloads'. Done once."""
    original = getattr(browser, "_run_on_tab", None)
    if original is None or getattr(original, "follows_windows", False):
        return

    def run_on_tab(session, body, *, read_only=False):
        opened = _follow_new_window(browser.client, session)  # since the last call: late popup, or opened by hand
        out = original(session, body, read_only=read_only)
        opened = _follow_new_window(browser.client, session) or opened  # opened by this very action
        downloads = None
        if not read_only:  # a click may have started a download: save it now, no second tool to think of
            try:
                downloads = _collect_downloads(browser, session)
            except Exception:
                downloads = None
            if downloads and not (downloads["files"] or downloads.get("in_progress") or downloads.get("failed")):
                downloads = None
        if not (opened or downloads):
            return out
        try:
            payload = json.loads(out)
        except ValueError:
            return out
        if not isinstance(payload, dict):
            return out
        if opened:
            payload["new_window"] = opened
        if downloads:
            payload["downloads"] = downloads
        return browser._dumps(payload, default=str)

    run_on_tab.follows_windows = True
    browser._run_on_tab = run_on_tab


def check_tabs_available() -> bool:
    browser = _camofox()
    if not (browser and browser.check_camofox_configured()):
        return False
    _install_window_follow(browser)  # checked when the tool list is built, once camofox has loaded
    return True


def handle_tabs(args, **kwargs):
    browser = _camofox()
    if browser is None:
        return _INACTIVE
    client, action = browser.client, str(args.get("action") or "list")
    tab_id, url = str(args.get("tab_id") or ""), str(args.get("url") or "")
    try:
        session = client.get_session(kwargs.get("task_id"))
        if action == "open":
            url, refusal = browser.policy.navigation_policy_error(url)
            if refusal is not None:
                return browser._dumps(refusal)
            data = client.create_tab({"userId": session["user_id"], "listItemId": session["session_key"], "url": url})
            session["tab_id"] = data.get("tabId")
            session["known_tabs"] = {t["tabId"] for t in _session_tabs(client, session)}
            return browser._dumps({"success": True, "tab_id": session["tab_id"], "url": data.get("url") or url,
                                   "note": "The new tab is current; the other windows stay open."})
        tabs = _session_tabs(client, session)
        session["known_tabs"] = {t["tabId"] for t in tabs}
        listing = [{"tab_id": t["tabId"], "url": t.get("url", ""), "title": t.get("title", ""),
                    "current": t["tabId"] == session["tab_id"]} for t in tabs]
        if action == "list":
            return browser._dumps({"success": True, "tabs": listing})
        if action not in ("switch", "close"):
            return browser._fail(f"Unknown action {action!r}: list, switch, open or close.")
        if tab_id not in session["known_tabs"]:
            return browser._fail(f"Unknown tab_id {tab_id!r}: call browser_tabs action=list.")
        if action == "switch":
            session["tab_id"] = tab_id
            try:
                client.post(client.tab_path(session, "activate"), {"userId": session["user_id"]})
            except Exception:
                pass  # only brings it to the front on the user's screen; the switch itself is done
            tab = next(t for t in listing if t["tab_id"] == tab_id)
            return browser._dumps({"success": True, "tab_id": tab_id, "url": tab["url"], "title": tab["title"]})
        client.delete(f"/tabs/{tab_id}", client.user_params(session))
        if session["tab_id"] == tab_id:
            client.resync_tab(session)
        return browser._dumps({"success": True, "closed": tab_id, "current_tab_id": session["tab_id"]})
    except Exception as e:
        return browser._fail(str(e))


def register(ctx):
    tools = (
        (BROWSER_UPLOAD_FILE, handle_upload_file, check_upload_available, "📎"),
        (BROWSER_GET_DOWNLOADS, handle_get_downloads, check_downloads_available, "📥"),
        (BROWSER_TABS, handle_tabs, check_tabs_available, "🗂️"),
    )
    for schema, handler, check, emoji in tools:
        if registry.get_entry(schema["name"]) is None:
            ctx.register_tool(name=schema["name"], toolset="camofox", schema=schema, handler=handler,
                              check_fn=check, emoji=emoji)
