"""File upload and download on the official Camofox plugin's tab (camofox-browser >= 1.19.0), its
windows (popups followed, browser_tabs to list, switch, open and close), and the server's cheaper reads:
links, actionables, tables, extraction, waiting, site searches and YouTube captions. Snapshots over the
server's 80 000-char page are fetched whole. browser_click_css clicks what the snapshot gives no ref to.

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


_SERVER_TAIL_CHARS = 5000  # ponytail: camofox-browser lib/snapshot.js SNAPSHOT_TAIL_CHARS; the length check below catches a change
_MAX_SNAPSHOT_PAGES = 40


def _whole_snapshot(get_page, logger=None) -> dict:
    """The server cuts a snapshot over 80 000 chars into pages (offset / nextOffset), each followed by the
    page's last 5 000 chars. Fetch every page and rebuild the whole tree, so the stored full snapshot,
    browser_get_images and the refs past the first page are not lost. Falls back to the first page."""
    first = get_page(0)
    if not first.get("truncated") or not first.get("hasMore"):
        return first
    total, data, offset, parts = int(first.get("totalChars") or 0), first, 0, []
    for _ in range(_MAX_SNAPSHOT_PAGES):
        text = data.get("snapshot") or ""
        if not data.get("hasMore"):
            chunk = text[:max(len(text) - _SERVER_TAIL_CHARS - 1, 0)]
            parts.append(chunk)
            missing = total - offset - len(chunk)
            if missing > 0:
                parts.append(text[-missing:])
            break
        end = int(data["nextOffset"])
        parts.append(text[:end - offset])
        offset, data = end, get_page(end)
    whole = "".join(parts)
    if len(whole) != total:
        return first
    return {**first, "snapshot": whole, "truncated": False, "hasMore": False, "nextOffset": None}


def _install_whole_snapshot(browser) -> None:
    """Wrap the camofox plugin's ``_snapshot_data`` (every snapshot read goes through it). Done once."""
    original = getattr(browser, "_snapshot_data", None)
    if original is None or getattr(original, "whole", False):
        return
    client = browser.client

    def snapshot_data(session):
        def page(offset):
            if not offset:
                return original(session)
            return client.get(client.tab_path(session, "snapshot"), params={**client.user_params(session), "offset": offset})
        try:
            return _whole_snapshot(page)
        except Exception:
            return original(session)

    snapshot_data.whole = True
    browser._snapshot_data = snapshot_data


def check_upload_available() -> bool:
    browser = _camofox()
    return bool(browser and browser.check_camofox_configured() and _uploads_dirs(browser.client)[0])


def check_downloads_available() -> bool:
    browser = _camofox()
    if not (browser and browser.check_camofox_configured()):
        return False
    _install_whole_snapshot(browser)  # checked when the tool list is built, once camofox has loaded
    return True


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
            # blob: downloads (file built by the page) need the local camofox-browser fix of 11/12/2026, which saves
            # them like any download; without it they fail with "Permission denied to access property constructor".
            entry["hint"] = ("Do not retry with JavaScript or a screenshot. Click the download link again once; if it still "
                             "fails, look for a direct link or an e-mail copy of the file, then tell the user what failed.")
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
    _install_whole_snapshot(browser)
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


# ---- Reading tools: cheaper than a full snapshot (camofox-browser routes the official plugin leaves out) ----

BROWSER_LINKS = {
    "name": "browser_links",
    "description": "List the links of the current page (text and URL) without the full snapshot: far fewer tokens when you only need to know where to go next. 'contains' keeps the links whose text or URL contains that text (case ignored). Paginated: pass the returned next_offset to see more. Requires browser_navigate first.",
    "parameters": {
        "type": "object",
        "properties": {
            "contains": {"type": "string", "description": "Optional filter on link text or URL (e.g. 'pdf', 'contact', '2026')."},
            "offset": {"type": "integer", "description": "Default 0."},
            "limit": {"type": "integer", "description": "Default 50, at most 200."},
        },
        "required": [],
    },
}

BROWSER_ACTIONABLES = {
    "name": "browser_actionables",
    "description": "List only what can be clicked or filled on the current page (links, buttons, menus, text inputs), each with its ref for browser_click / browser_type. Lighter than browser_snapshot when you just need to pick the next action; use browser_snapshot to read the page text. Requires browser_navigate first.",
    "parameters": {
        "type": "object",
        "properties": {"limit": {"type": "integer", "description": "Default 40, at most 200."}},
        "required": [],
    },
}

BROWSER_TABLE_ROWS = {
    "name": "browser_table_rows",
    "description": "Read a data table of the current page as clean rows aligned with its headers (merged cells expanded), page by page. Without table_id: lists the page's tables (table_id, headers, row count, first rows). With table_id: returns rows from 'offset'; pass next_offset for the following ones. Much cheaper and more reliable than reading a table from the snapshot. Requires browser_navigate first.",
    "parameters": {
        "type": "object",
        "properties": {
            "table_id": {"type": "string", "description": "A table_id from the listing (call without it first)."},
            "offset": {"type": "integer", "description": "Row to start from. Default 0."},
        },
        "required": [],
    },
}

BROWSER_EXTRACT = {
    "name": "browser_extract",
    "description": "Read the text of several elements of the current page at once, as a small JSON object: give each value a name and the ref it sits in (refs from the latest browser_snapshot or browser_actionables). Useful to collect the same fields (price, date, status...) on several pages without re-reading each snapshot.",
    "parameters": {
        "type": "object",
        "properties": {
            "fields": {
                "type": "object",
                "description": "Name -> ref, e.g. {\"price\": \"e12\", \"title\": \"e4\"}.",
                "additionalProperties": {"type": "string"},
            },
        },
        "required": ["fields"],
    },
}

BROWSER_WAIT = {
    "name": "browser_wait",
    "description": "Wait until the current page has finished loading (network quiet), optionally closing the cookie/consent banner, then return a fresh snapshot. Use it once after an action that loads slowly, instead of calling browser_snapshot again and again.",
    "parameters": {
        "type": "object",
        "properties": {
            "timeout_s": {"type": "integer", "description": "Maximum wait in seconds. Default 10, at most 60."},
            "dismiss_consent": {"type": "boolean", "description": "Also accept/close a cookie consent banner. Default false."},
        },
        "required": [],
    },
}

_SEARCH_URLS = {
    "google": "https://www.google.com/search?q={}",
    "youtube": "https://www.youtube.com/results?search_query={}",
    "reddit": "https://www.reddit.com/search.json?q={}&limit=25",
    "reddit_subreddit": "https://www.reddit.com/r/{}.json?limit=25",
    "wikipedia": "https://fr.wikipedia.org/wiki/Special:Search?search={}",
    "amazon": "https://www.amazon.fr/s?k={}",
    "twitter": "https://twitter.com/search?q={}",
    "linkedin": "https://www.linkedin.com/search/results/all/?keywords={}",
    "instagram": "https://www.instagram.com/explore/tags/{}",
    "tiktok": "https://www.tiktok.com/search?q={}",
    "spotify": "https://open.spotify.com/search/{}",
    "twitch": "https://www.twitch.tv/search?term={}",
    "yelp": "https://www.yelp.com/search?find_desc={}",
    "netflix": "https://www.netflix.com/search?q={}",
}  # ponytail: copy of camofox-browser lib/macros.js (Wikipedia and Amazon in French); check it on a server upgrade

BROWSER_SEARCH = {
    "name": "browser_search",
    "description": "Search a site in the Camofox browser and return the results page (like browser_navigate). For an ordinary web search, prefer the web search tool, which is cheaper; use this for sites that block it or need the browser (Google results as a person sees them, YouTube, Reddit, Amazon, LinkedIn...). reddit and reddit_subreddit return Reddit's JSON (compact). For reddit_subreddit, 'query' is the subreddit name.",
    "parameters": {
        "type": "object",
        "properties": {
            "site": {"type": "string", "enum": sorted(_SEARCH_URLS)},
            "query": {"type": "string"},
        },
        "required": ["site", "query"],
    },
}

BROWSER_YOUTUBE_TRANSCRIPT = {
    "name": "browser_youtube_transcript",
    "description": "Get the captions of a YouTube video as timestamped text, without opening the browser or downloading audio. Tries the requested language, then English. Use it to know what a video says before (or instead of) watching it.",
    "parameters": {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "youtube.com/watch, youtu.be, shorts or embed URL."},
            "language": {"type": "string", "description": "Caption language code. Default 'fr'."},
        },
        "required": ["url"],
    },
}


BROWSER_CLICK_CSS = {
    "name": "browser_click_css",
    "description": "Real mouse click on a VISIBLE element that has no ref in browser_snapshot / browser_actionables: a <div> or <span> acting as a button, an <a> without href, a calendar arrow, an icon. Give its CSS selector, its text, or both. Several matches: the candidates are listed, call again with nth. Covered by a banner or dialog: it says by what, nothing is clicked. Same rules as browser_click for what needs the user's approval. Use it before ever asking the user to click for you, then check the effect with browser_snapshot.",
    "parameters": {
        "type": "object",
        "properties": {
            "selector": {"type": "string", "description": "CSS selector, e.g. '#send-message' or '.ui-datepicker-next'."},
            "text": {"type": "string", "description": "Text the element shows, case ignored, e.g. 'Add a message'."},
            "nth": {"type": "integer", "description": "Which candidate to click, 1 = the first."},
        },
        "required": [],
    },
}

_CLICK_MARK = "data-hermes-click"
# Finds the visible matches (open shadow roots included), marks the chosen one and says what covers it. Looking first
# matters: on a selector that matches nothing visible, the server waits 30 s, then destroys the tab and its form; on
# a covered element it clicks the overlay and answers ok.
_FIND_JS = """((css, text, nth, mark) => {
  const roots = [document];
  for (const r of roots) for (const e of r.querySelectorAll('*')) if (e.shadowRoot) roots.push(e.shadowRoot);
  const all = (q) => roots.flatMap(r => [...r.querySelectorAll(q)]);
  const norm = (t) => (t || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  const html = (e) => e.outerHTML.replace(/\\s+/g, ' ').slice(0, 130) + ' | text: ' + (e.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 60);
  all('[' + mark + ']').forEach(e => e.removeAttribute(mark));
  let found = all(css || 'body *').filter(e => {
    const b = e.getBoundingClientRect();
    return b.width && b.height && getComputedStyle(e).visibility === 'visible';
  });
  if (text) {
    found = found.filter(e => norm(e.innerText || e.value).includes(norm(text)));
    found = found.filter(e => !found.some(o => o !== e && e.contains(o)));
  }
  if (!found.length || (found.length > 1 && !nth) || nth > found.length)
    return {count: found.length, candidates: found.slice(0, 10).map(html)};
  const el = found[(nth || 1) - 1];
  el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
  const b = el.getBoundingClientRect();
  const top = el.getRootNode().elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
  if (top && !el.contains(top) && !top.contains(el)) return {count: 1, covered_by: html(top)};
  el.setAttribute(mark, '1');
  return {count: 1, element: html(el)};
})"""


def _int(value, default, low, high):
    try:
        return min(max(int(value), low), high)
    except (TypeError, ValueError):
        return default


def handle_links(args, **kwargs):
    browser = _camofox()
    if browser is None:
        return _INACTIVE
    client, needle = browser.client, str(args.get("contains") or "").strip().lower()
    offset, limit = _int(args.get("offset"), 0, 0, 10**6), _int(args.get("limit"), 50, 1, 200)

    def body(session):
        params = dict(client.user_params(session))
        if needle:  # the server does not filter: take every link, keep the matching ones
            params.update(offset=0, limit=5000)
        else:
            params.update(offset=offset, limit=limit)
        data = client.get(client.tab_path(session, "links"), params=params)
        links, page = data.get("links") or [], data.get("pagination") or {}
        if needle:
            links = [l for l in links if needle in f"{l.get('text', '')} {l.get('url', '')}".lower()]
            total, links = len(links), links[offset:offset + limit]
        else:
            total = page.get("total", len(links))
        result = {"success": True, "total": total, "offset": offset, "links": browser.policy.redact_output(links)}
        if offset + len(links) < total:
            result["next_offset"] = offset + len(links)
        return browser._dumps(result)

    return browser._with_tab(kwargs.get("task_id"), body, read_only=True)


def handle_actionables(args, **kwargs):
    browser = _camofox()
    if browser is None:
        return _INACTIVE
    client, limit = browser.client, _int(args.get("limit"), 40, 1, 200)

    def body(session):
        data = client.get(client.tab_path(session, "actionables"), params={**client.user_params(session), "limit": limit})
        items = [{k: v for k, v in (("ref", a.get("ref")), ("role", a.get("role")), ("label", a.get("label")),
                                    ("href", a.get("href")), ("disabled", a.get("disabled") or None),
                                    ("download", a.get("download") or None)) if v}
                 for a in data.get("actionables") or [] if a.get("visible", True)]
        result = {"success": True, "url": data.get("url", ""), "actionables": browser.policy.redact_output(items)}
        inputs = [{k: v for k, v in (("ref", i.get("ref")), ("label", i.get("label")), ("type", i.get("inputType")),
                                     ("read_only", (i.get("state") or {}).get("readOnly") or None)) if v}
                  for i in data.get("inputs") or [] if (i.get("state") or {}).get("visible", True)]
        if inputs:
            result["inputs"] = browser.policy.redact_output(inputs)
        return browser._dumps(result)

    return browser._with_tab(kwargs.get("task_id"), body, read_only=True)


def handle_click_css(args, **kwargs):
    browser = _camofox()
    if browser is None:
        return _INACTIVE
    client = browser.client
    css, text = str(args.get("selector") or "").strip(), str(args.get("text") or "").strip()
    nth = _int(args.get("nth"), 0, 0, 10000)
    if not (css or text):
        return browser._fail("Give a CSS selector, a text, or both.")
    find = f"{_FIND_JS}({json.dumps(css)}, {json.dumps(text)}, {nth}, {json.dumps(_CLICK_MARK)})"

    def body(session):
        try:
            found = client.post(client.tab_path(session, "evaluate"),
                                {"userId": session["user_id"], "expression": find}).get("result") or {}
        except Exception as e:
            if browser._tab_gone(e):
                raise
            return browser._fail(f"The page refused this lookup (invalid CSS selector?): {e}")
        found = browser.policy.redact_output(found)
        if found.get("covered_by"):
            return browser._fail(f"Not clicked: covered by {found['covered_by']}. Close that banner or dialog first "
                                 "(browser_wait dismiss_consent=true, or browser_press Escape), then retry.")
        if not found.get("element"):
            hint = "pass nth" if found.get("count") else "check it with browser_console, or scroll/wait if it loads late"
            return browser._dumps({"success": False, "error": f"Not clicked: {found.get('count', 0)} visible matches, {hint}.",
                                   "candidates": found.get("candidates") or []})
        data = client.post(client.tab_path(session, "click"),
                           {"userId": session["user_id"], "selector": f"[{_CLICK_MARK}]:visible"})
        return browser._dumps({"success": True, "clicked": found["element"], "url": data.get("url", "")})

    return browser._with_tab(kwargs.get("task_id"), body)


def handle_table_rows(args, **kwargs):
    browser = _camofox()
    if browser is None:
        return _INACTIVE
    client, table_id = browser.client, str(args.get("table_id") or "").strip()
    offset = _int(args.get("offset"), 0, 0, 10**6)

    def body(session):
        if not table_id:
            tables = ((browser._snapshot_data(session).get("structure") or {}).get("tables")) or []
            listing = [{"table_id": t.get("tableId"), "headers": t.get("headers") or t.get("columns") or [],
                        "rows": t.get("rowCount"), "first_rows": (t.get("rows") or [])[:3]} for t in tables]
            note = "Call again with a table_id to read its rows." if listing else "No data table on this page."
            return browser._dumps({"success": True, "tables": browser.policy.redact_output(listing), "note": note})
        data = client.get(client.tab_path(session, f"tables/{quote(table_id, safe='')}/rows"),
                          params={**client.user_params(session), "offset": offset})
        if data.get("error"):
            return browser._fail(f"{data['error']} — call browser_table_rows without table_id to list the tables.")
        rows = data.get("rows") or []
        result = {"success": True, "table_id": table_id, "fields": data.get("fields") or [],
                  "total_rows": data.get("totalRows"), "offset": data.get("offset", offset),
                  "rows": browser.policy.redact_output(rows)}
        if (data.get("totalRows") or 0) > result["offset"] + len(rows):
            result["next_offset"] = result["offset"] + len(rows)
        return browser._dumps(result)

    return browser._with_tab(kwargs.get("task_id"), body, read_only=True)


def handle_extract(args, **kwargs):
    browser = _camofox()
    if browser is None:
        return _INACTIVE
    fields = args.get("fields")
    if not isinstance(fields, dict) or not fields:
        return browser._fail("'fields' must map names to refs, e.g. {\"price\": \"e12\"}.")
    schema = {"type": "object",
              "properties": {str(k): {"type": "string", "x-ref": str(v).lstrip("@")} for k, v in fields.items()}}

    def body(session):
        browser._snapshot_data(session)  # the server resolves refs against its latest snapshot
        data = browser.client.post(browser.client.tab_path(session, "extract"),
                                   {"userId": session["user_id"], "schema": schema})
        if data.get("ok") is False:
            return browser._fail(data.get("error") or "Camofox could not extract these fields.")
        return browser._dumps({"success": True, "data": browser.policy.redact_output(data.get("data") or {})})

    return browser._with_tab(kwargs.get("task_id"), body, read_only=True)


def handle_wait(args, **kwargs):
    browser = _camofox()
    if browser is None:
        return _INACTIVE
    timeout_s = _int(args.get("timeout_s"), 10, 1, 60)
    dismiss = str(args.get("dismiss_consent")).lower() == "true"

    def body(session):
        data = browser.client.post(browser.client.tab_path(session, "wait"),
                                   {"userId": session["user_id"], "timeout": timeout_s * 1000, "dismissConsent": dismiss},
                                   timeout=timeout_s + 15)
        snapshot, count = browser._fetch_snapshot(session)
        return browser._dumps({"success": True, "ready": bool(data.get("ready")), "snapshot": snapshot,
                               "element_count": count})

    return browser._with_tab(kwargs.get("task_id"), body, read_only=not dismiss)


def handle_search(args, **kwargs):
    browser = _camofox()
    if browser is None:
        return _INACTIVE
    site, query = str(args.get("site") or ""), str(args.get("query") or "").strip()
    if site not in _SEARCH_URLS or not query:
        return browser._fail(f"Give a query and one of these sites: {', '.join(sorted(_SEARCH_URLS))}.")
    return browser.browser_navigate(_SEARCH_URLS[site].format(quote(query, safe="")), task_id=kwargs.get("task_id"))


def handle_youtube_transcript(args, **kwargs):
    browser = _camofox()
    if browser is None:
        return _INACTIVE
    url, language = str(args.get("url") or "").strip(), str(args.get("language") or "fr").strip()
    if not url:
        return browser._fail("A YouTube URL is required.")
    try:
        fallback = None
        for lang in dict.fromkeys([language, "en"]):
            data = browser.client.post("/youtube/transcript", {"url": url, "languages": [lang]}, timeout=180)
            if data.get("status") != "ok" or not data.get("transcript"):
                continue
            # ponytail: no title = the server fell back to reading the page, which may return any caption track
            # under the requested language code; trust it only when yt-dlp found nothing in either language
            if data.get("video_title"):
                break
            fallback = fallback or data
        else:
            data = fallback
        if not data:
            return browser._fail("No captions for this video.")
        transcript = browser.policy.truncate_snapshot(browser.policy.redact_text(data["transcript"]), max_chars=30000)
        result = {"success": True, "title": data.get("video_title", ""), "video_id": data.get("video_id"),
                  "language": data.get("language") if data.get("video_title") else "unknown", "transcript": transcript}
        if not data.get("video_title"):
            result["note"] = "Captions read from the page: their language may differ from the one asked."
        return browser._dumps(result)
    except Exception as e:
        return browser._fail(f"Transcript failed: {e}")


def register(ctx):
    tools = (
        (BROWSER_UPLOAD_FILE, handle_upload_file, check_upload_available, "📎"),
        (BROWSER_GET_DOWNLOADS, handle_get_downloads, check_downloads_available, "📥"),
        (BROWSER_TABS, handle_tabs, check_tabs_available, "🗂️"),
        (BROWSER_LINKS, handle_links, check_downloads_available, "🔗"),
        (BROWSER_ACTIONABLES, handle_actionables, check_downloads_available, "👆"),
        (BROWSER_CLICK_CSS, handle_click_css, check_downloads_available, "🎯"),
        (BROWSER_TABLE_ROWS, handle_table_rows, check_downloads_available, "📊"),
        (BROWSER_EXTRACT, handle_extract, check_downloads_available, "🧲"),
        (BROWSER_WAIT, handle_wait, check_downloads_available, "⏳"),
        (BROWSER_SEARCH, handle_search, check_downloads_available, "🔎"),
        (BROWSER_YOUTUBE_TRANSCRIPT, handle_youtube_transcript, check_downloads_available, "📺"),
    )
    for schema, handler, check, emoji in tools:
        if registry.get_entry(schema["name"]) is None:
            ctx.register_tool(name=schema["name"], toolset="camofox", schema=schema, handler=handler,
                              check_fn=check, emoji=emoji)
