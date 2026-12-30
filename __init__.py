"""Files, windows and cheaper reads for the Camofox browser, beside the official camofox plugin.

Written on hermes_sdk only: the tools talk to the Camofox server themselves, on the tab the camofox plugin
opened for the task, and one tool_execution middleware completes the official browser_* results."""

import functools
import json
from typing import Annotated, Literal
from urllib.parse import quote, urlsplit

import requests
from pydantic import Field

from hermes_sdk import Plugin, Services, ToolCall, ToolError, middleware

from . import files, page
from .server import Browser, Browsers, Refused, Server

plugin = Plugin()
browsers = Browsers()

_READS = {"browser_snapshot", "browser_vision", "browser_get_images", "browser_links", "browser_actionables",
          "browser_table_rows", "browser_extract"}
_ACTIONS = {"browser_click", "browser_type", "browser_press", "browser_scroll", "browser_back", "browser_console",
            "browser_click_css", "browser_upload_file", "browser_wait"}
# These find their own target instead of using refs, so they need no snapshot first.
_OTHERS = {"browser_navigate", "browser_vault", "browser_exec", "browser_get_downloads"}
_OFFICIAL = {"browser_snapshot", "browser_vision", "browser_get_images", "browser_click", "browser_type",
             "browser_press", "browser_scroll", "browser_back", "browser_console", "browser_vault", "browser_exec"}
_TAB_GONE = "The browser tab is gone or changed. Call browser_snapshot, or browser_navigate to open the page again."


def configured(services: Services) -> bool:
    return bool(services.secrets.get("CAMOFOX_URL"))


def can_upload(services: Services) -> bool:
    return configured(services) and bool(files.uploads_dirs(services)[0])


def _explain(services: Services, exc: Exception) -> str:
    if isinstance(exc, Refused):
        return services.redaction.redact(str(exc))  # may quote the page
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status == 410 or (status == 404 and "Tab not found" in str(exc)):
        return _TAB_GONE
    if status is None and isinstance(exc, requests.RequestException):
        return f"The Camofox server did not answer ({type(exc).__name__})."
    return services.redaction.redact(str(exc)) or type(exc).__name__


def _tool(available=configured, emoji: str = ""):
    """Declare a camofox tool whose expected failures reach the model as errors, and whose page content is
    redacted."""
    def declare(fn):
        @functools.wraps(fn)
        def run(call: ToolCall, *args, **kwargs):
            try:
                return call.services.redaction.redact_value({"success": True, **fn(call, *args, **kwargs)})
            except (Refused, requests.RequestException, OSError, ValueError) as exc:
                return ToolError(_explain(call.services, exc), {"success": False})
        return plugin.tool(run, available=available, toolset="camofox", emoji=emoji)
    return declare


def _browser(call: ToolCall) -> Browser:
    return browsers.need(call.services, call.task_id)


# ---- The official tools, completed ----

@plugin.middleware(middleware.tool_execution)
def follow_windows(ctx: middleware.MiddlewareContext, event: middleware.ToolExecution, next_call: middleware.Next):
    """Before and after each browser action, look for a window that opened, so that it becomes current; return
    the file the action downloaded with its result; never let an action land in a window nobody has read."""
    name, services = event.tool_name, ctx.services
    if name not in _READS | _ACTIONS | _OTHERS:
        return next_call()
    browser = opened = None
    try:
        browser = browsers.find(services, event.task_id)
        if browser is not None:
            opened = browser.look()
    except (requests.RequestException, ValueError) as exc:
        # The server is unreachable or confused: only the official tool's own tab is safe to go on with.
        if browser is not None and (browser.current != browser.home or browser.unread):
            return _answer({"success": False, "error": _explain(services, exc)})
        return next_call()

    if browser is not None and browser.unread and name in _ACTIONS and not _only_waits(name, event.args):
        return _answer({"success": False, "error": "Window changed. Nothing was sent. Call browser_snapshot on the "
                                                   "intended window before acting."}, new_window=opened)
    forward = None
    if browser is not None and browser.current != browser.home and name in _OFFICIAL and not (
            name == "browser_vault" and event.args.get("action") == "list"):
        try:
            result = services.redaction.redact_value(page.replay(services, browser, name, event.args))
        except (Refused, requests.RequestException, ValueError) as exc:
            result = {"success": False, "error": _explain(services, exc)}
    else:
        forward = next_call()
        result = _payload(forward)
    if result is None:
        return forward

    done = result.get("success") is not False and not result.get("error")
    downloads = None
    try:
        if browser is None:  # the first navigation has just opened the tab
            browser = browsers.find(services, event.task_id)
            if browser is not None and done:
                browser.known = set()
        if browser is not None:
            landed = str(result.get("url") or "") if name == "browser_navigate" and done else None
            opened = browser.look(landed) or opened
            if name == "browser_snapshot" and forward is not None and done and opened is None:
                browser.unread = False
            if browser.current and name not in _READS and name != "browser_get_downloads":
                downloads = files.collect(services, browser, automatic=True)
    except (requests.RequestException, ValueError):
        pass  # the action itself is done and its result stands
    if not (opened or downloads) and forward is not None:
        return forward
    return _answer(result, new_window=opened, downloads=downloads)


def _only_waits(name: str, args) -> bool:
    return name == "browser_wait" and not args.get("dismiss_consent")


def _payload(forward: middleware.Forward) -> dict | None:
    """The tool result as an object, None when it is anything else."""
    value = forward.value
    if isinstance(value, str) and not forward.lossy:
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return dict(value) if isinstance(value, dict) else None


def _answer(result: dict, **extra) -> middleware.Return:
    return middleware.Return(json.dumps({**result, **{key: value for key, value in extra.items() if value}},
                                        ensure_ascii=False))


# ---- Files ----

# The server always fills the first file input of the page, whatever the ref. To reach another one, it is given a
# temporary input placed first, whose file is then moved to the chosen field, with the events a user's choice sends.
_FILE_FIELDS_JS = """((step, nth) => {
  const roots = [document], mark = 'data-hermes-upload', chosen = 'data-hermes-field';
  for (const r of roots) for (const e of r.querySelectorAll('*')) if (e.shadowRoot) roots.push(e.shadowRoot);
  const all = roots.flatMap(r => [...r.querySelectorAll('input[type="file"]')]);
  const temporary = all.filter(e => e.hasAttribute(mark));
  const fields = all.filter(e => !e.hasAttribute(mark));
  const name = (e) => [[...(e.labels || [])].map(l => l.innerText).join(' '), e.getAttribute('aria-label'), e.name, e.id]
    .map(t => (t || '').replace(/\\s+/g, ' ').trim()).filter(Boolean).join(' | ').slice(0, 120) || 'unnamed';
  if (step === 'list') return {fields: fields.map((e, i) =>
    ({nth: i + 1, field: name(e), accept: e.accept, attached: [...e.files].map(f => f.name)}))};
  if (step === 'prepare') {
    temporary.forEach(e => e.remove());
    fields.forEach(e => e.removeAttribute(chosen));
    fields[nth - 1].setAttribute(chosen, '');
    const input = document.createElement('input');
    input.type = 'file';
    input.hidden = true;
    input.setAttribute(mark, '');
    for (const type of ['input', 'change']) input.addEventListener(type, e => e.stopPropagation());
    document.documentElement.prepend(input);
    return {};
  }
  const target = fields.find(e => e.hasAttribute(chosen)), files = temporary[0] && temporary[0].files;
  const done = Boolean(target && files && files.length);
  if (done) target.files = files;
  temporary.forEach(e => e.remove());
  fields.forEach(e => e.removeAttribute(chosen));
  if (!done) return {};
  for (const type of ['input', 'change']) target.dispatchEvent(new Event(type, {bubbles: true, composed: true}));
  return {attached: name(target)};
})"""


@_tool(can_upload, "📎")
def browser_upload_file(
    call: ToolCall,
    path: Annotated[str, Field(description="File to attach, under the Hermes cache (e.g. cache/documents, "
                                           "cache/images) or this plugin's uploads folder.")],
    ref: Annotated[str, Field(description="Ref of the button that opens the file picker, when the page has no file "
                                          "field yet.")] = "",
    nth: Annotated[int, Field(ge=0, description="Which file field to fill when the page has several, 1 = the first.")] = 0,
):
    """Attach a local file to a form on the current page (a document, a photo). Several file fields: they are listed,
    call again with nth. It does not send the form: submit it with browser_click as usual, under the same approval
    rules. Requires browser_navigate first."""
    browser = _browser(call)

    def fields(step: str) -> dict:
        return browser.post("evaluate", {"expression": f"{_FILE_FIELDS_JS}({json.dumps(step)}, {nth})"}).get("result") or {}

    found = fields("list").get("fields") or []
    if nth > len(found) or (len(found) > 1 and not nth):
        return {"success": False, "error": f"Nothing attached: file fields on the page: {len(found)}. "
                                           f"Call again {'with the nth of the one to fill' if found else 'without nth'}.",
                "fields": found}
    body = {"path": files.stage_upload(call.services, path)}
    if ref:
        body["ref"] = ref.lstrip("@")
    several, moved = len(found) > 1, {}
    if several:
        fields("prepare")
    try:
        data = browser.post("upload", body)
    finally:
        if several:
            moved = fields("move")
    if data.get("ok") is False or data.get("success") is False:
        raise Refused(data.get("error") or "Camofox could not attach the file.")
    if several and not moved.get("attached"):
        raise Refused("The page changed while the file was being attached. Check it with browser_snapshot, then retry.")
    return {"uploaded": path.rsplit("/", 1)[-1], "via": data.get("via", ""), **({"field": moved["attached"]} if several else {})}


@_tool(emoji="📥")
def browser_get_downloads(
    call: ToolCall,
    current_pdf: Annotated[bool, Field(description="Capture the PDF the current window displays in the viewer. "
                                                   "Only when a PDF is on screen and nothing was downloaded.")] = False,
):
    """Save the files the browser downloaded into cache/documents and return their paths, to read them or send them
    with MEDIA:<path>. A click that starts a download already returns it under 'downloads': look there first. Each
    file is returned once. For an in_progress file, call this again without clicking again."""
    browser = _browser(call)
    if current_pdf:
        browser.post("fetch-current-resource", timeout=120)
    result = files.collect(call.services, browser, automatic=False)
    if not result:
        return {"files": [], "note": "No new download. Check the preceding action's downloads.files before clicking "
                                     "again. Use current_pdf=true only for a PDF displayed in the window."}
    failed = result.get("failed")
    if failed and not (result.get("files") or result.get("in_progress")):
        return {"success": False, "error": failed[0]["error"], **result}
    return {"files": [], **result}


# ---- Windows ----

@_tool(emoji="🗂️")
def browser_tabs(
    call: ToolCall,
    action: Annotated[Literal["list", "switch", "open", "close"], Field(description="Default list.")] = "list",
    tab_id: Annotated[str, Field(description="For switch and close: a tab_id from action=list.")] = "",
    url: Annotated[str, Field(description="For open: the URL to load in the new tab.")] = "",
):
    """Windows and tabs of your browser session. A popup or a link that opens a new window (customer-service chat,
    message, sign-in) is followed automatically: the tool result then carries 'new_window'. action=list shows every
    open window; switch goes back to one (it also comes to the front on the user's screen); open loads a URL in a
    second tab WITHOUT leaving the current page, so a live chat or a half-filled form stays open while you check
    something else; close closes one you no longer need. After open, switch or a followed window, call
    browser_snapshot before acting. browser_vision and browser_get_images only see the main window."""
    browser = _browser(call)
    if action == "open":
        target = call.services.policy.check_navigation(url)
        if target.get("error") or not target.get("url"):
            raise Refused(target.get("error") or "Give a URL to open.")
        data = browser.server.post("/tabs", {"userId": browser.user, "listItemId": browser.key, "url": target["url"]}, 60)
        browser.look()
        browser.use(data["tabId"])
        if data.get("download") is True:
            browser.follow.add(browser.current)
            return {"tab_id": browser.current, "download": True, "note": "Download started: call browser_get_downloads."}
        return {"tab_id": browser.current, "url": data.get("url") or target["url"],
                "note": "The new tab is current; the other windows stay open. Call browser_snapshot before acting."}
    opened = browser.look()
    tabs = {tab["tabId"]: tab for tab in browser.tabs()}
    if action == "list":
        result = {"tabs": [{"tab_id": ident, "url": tab.get("url", ""), "title": tab.get("title", ""),
                            "current": ident == browser.current} for ident, tab in tabs.items()]}
        return {**result, "new_window": opened} if opened else result
    if tab_id not in tabs:
        raise Refused(f"Unknown tab_id {tab_id!r}: call browser_tabs action=list.")
    if action == "switch":
        browser.use(tab_id)
        try:
            browser.post("activate")
        except requests.RequestException:
            pass  # only brings it to the front on the user's screen; the switch itself is done
        return {"tab_id": tab_id, "url": tabs[tab_id].get("url", ""), "title": tabs[tab_id].get("title", "")}
    browser.server.request("DELETE", f"/tabs/{quote(tab_id, safe='')}", params={"userId": browser.user})
    browser.look()
    return {"closed": tab_id, "current_tab_id": browser.current or None}


# ---- Reading: cheaper than a full snapshot ----

@_tool(emoji="🔗")
def browser_links(
    call: ToolCall,
    contains: Annotated[str, Field(description="Optional filter on link text or URL, e.g. 'pdf', 'contact'.")] = "",
    offset: Annotated[int, Field(ge=0)] = 0,
    limit: Annotated[int, Field(ge=1, le=200)] = 50,
):
    """List the links of the current page (text and URL) without the full snapshot: far fewer tokens when you only need
    to know where to go next. 'contains' keeps the links whose text or URL contains that text, case ignored.
    Paginated: pass the returned next_offset to see more. Requires browser_navigate first."""
    needle, browser = contains.strip().lower(), _browser(call)
    if needle:  # the server does not filter: take every link, keep the matching ones
        links = [link for link in browser.get("links", offset=0, limit=5000).get("links") or []
                 if needle in f"{link.get('text', '')} {link.get('url', '')}".lower()]
        total, links = len(links), links[offset:offset + limit]
    else:
        data = browser.get("links", offset=offset, limit=limit)
        links = data.get("links") or []
        total = (data.get("pagination") or {}).get("total", len(links))
    result = {"total": total, "offset": offset, "links": links}
    return {**result, "next_offset": offset + len(links)} if links and offset + len(links) < total else result


@_tool(emoji="👆")
def browser_actionables(call: ToolCall, limit: Annotated[int, Field(ge=1, le=200)] = 40):
    """List only what can be clicked or filled on the current page (links, buttons, menus, text inputs), each with its
    ref for browser_click / browser_type. Lighter than browser_snapshot when you just need to pick the next action;
    use browser_snapshot to read the page text. Requires browser_navigate first."""
    browser = _browser(call)
    browser.get("snapshot")  # the server lists the refs of its latest snapshot: none in a window just opened
    data = browser.get("actionables", limit=limit)

    def keep(item: dict, names: dict) -> dict:
        return {key: item.get(source) for key, source in names.items() if item.get(source)}

    result = {"url": data.get("url", ""), "actionables": [
        keep(item, {key: key for key in ("ref", "role", "label", "href", "disabled", "download")})
        for item in data.get("actionables") or [] if item.get("visible", True)]}
    inputs = [{**keep(item, {"ref": "ref", "label": "label", "type": "inputType"}),
               **({"read_only": True} if (item.get("state") or {}).get("readOnly") else {})}
              for item in data.get("inputs") or [] if (item.get("state") or {}).get("visible", True)]
    return {**result, "inputs": inputs} if inputs else result


@_tool(emoji="📊")
def browser_table_rows(
    call: ToolCall,
    table_id: Annotated[str, Field(description="A table_id from the listing (call without it first).")] = "",
    offset: Annotated[int, Field(ge=0, description="Row to start from.")] = 0,
):
    """Read a data table of the current page as clean rows aligned with its headers (merged cells expanded), page by
    page. Without table_id: lists the page's tables (table_id, headers, row count, first rows). With table_id: returns
    rows from 'offset'; pass next_offset for the following ones. Much cheaper and more reliable than reading a table
    from the snapshot. Requires browser_navigate first."""
    browser = _browser(call)
    if not table_id:
        tables = (browser.get("snapshot").get("structure") or {}).get("tables") or []
        return {"tables": [{"table_id": table.get("tableId"), "headers": table.get("headers") or table.get("columns") or [],
                            "rows": table.get("rowCount"), "first_rows": (table.get("rows") or [])[:3]} for table in tables],
                "note": "Call again with a table_id to read its rows." if tables else "No data table on this page."}
    try:
        data = browser.get(f"tables/{quote(table_id, safe='')}/rows", offset=offset)
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404 and "Tab not found" not in str(exc):
            raise Refused(f"No table {table_id!r} on the page now: call browser_table_rows without table_id to list "
                          "the tables.") from None
        raise
    rows, start, total = data.get("rows") or [], data.get("offset", offset), data.get("totalRows") or 0
    result = {"table_id": table_id, "fields": data.get("fields") or [], "total_rows": total, "offset": start, "rows": rows}
    return {**result, "next_offset": start + len(rows)} if rows and total > start + len(rows) else result


@_tool(emoji="🧲")
def browser_extract(
    call: ToolCall,
    fields: Annotated[dict[str, str], Field(description='Name -> ref, e.g. {"price": "e12", "title": "e4"}.', min_length=1)],
):
    """Read the text of several elements of the current page at once, as a small JSON object: give each value a name and
    the ref it sits in (refs from the latest browser_snapshot or browser_actionables). Useful to collect the same fields
    (price, date, status...) on several pages without re-reading each snapshot."""
    browser = _browser(call)
    browser.get("snapshot")  # the server resolves refs against its latest snapshot
    data = browser.post("extract", {"schema": {"type": "object", "properties": {
        name: {"type": "string", "x-ref": ref.lstrip("@")} for name, ref in fields.items()}}})
    if data.get("ok") is False:
        raise Refused(data.get("error") or "Camofox could not extract these fields.")
    return {"data": data.get("data") or {}}


@_tool(emoji="⏳")
def browser_wait(
    call: ToolCall,
    selector: Annotated[str, Field(description="Optional CSS or Playwright selector (Camofox Browser 1.20+).")] = "",
    state: Annotated[Literal["visible", "hidden", "attached", "detached"],
                     Field(description="State of the selector to wait for.")] = "visible",
    timeout_s: Annotated[int, Field(ge=1, le=60)] = 10,
    dismiss_consent: Annotated[bool, Field(description="Also accept or close a cookie consent banner.")] = False,
):
    """Wait for a selector to reach a state, or for the page to settle if no selector is given. Return a fresh snapshot.
    A selector timeout leaves the tab open."""
    browser, body = _browser(call), {"timeout": timeout_s * 1000, "dismissConsent": dismiss_consent}
    if selector:
        body.update(selector=selector, state=state)
    try:
        data = browser.post("wait", body, timeout_s + 15)
    except requests.HTTPError as exc:
        if selector and exc.response is not None and exc.response.status_code == 408:
            raise Refused("Selector timed out; the tab is still open. Inspect it before acting.") from None
        raise
    if selector and (data.get("selector") != selector or data.get("state") != state):
        raise Refused("The server did not confirm the requested selector. It needs Camofox Browser 1.20 or later.")
    return {"ready": bool(data.get("ready")), **page.snapshot(call.services, browser)}


# ---- Clicking what has no ref ----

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


@_tool(emoji="🎯")
def browser_click_css(
    call: ToolCall,
    selector: Annotated[str, Field(description="CSS selector, e.g. '#send-message' or '.ui-datepicker-next'.")] = "",
    text: Annotated[str, Field(description="Text the element shows, case ignored, e.g. 'Add a message'.")] = "",
    nth: Annotated[int, Field(ge=0, description="Which candidate to click, 1 = the first.")] = 0,
):
    """Real mouse click on a VISIBLE element that has no ref in browser_snapshot / browser_actionables: a <div> or <span>
    acting as a button, an <a> without href, a calendar arrow, an icon. Give its CSS selector, its text, or both. Several
    matches: the candidates are listed, call again with nth. Covered by a banner or dialog: it says by what, nothing is
    clicked. Same rules as browser_click for what needs the user's approval. Use it before ever asking the user to click
    for you, then check the effect with browser_snapshot."""
    if not (selector.strip() or text.strip()):
        raise Refused("Give a CSS selector, a text, or both.")
    browser = _browser(call)
    arguments = ", ".join(json.dumps(value) for value in (selector.strip(), text.strip(), nth, _CLICK_MARK))
    try:
        found = browser.post("evaluate", {"expression": f"{_FIND_JS}({arguments})"}).get("result") or {}
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code in (404, 410):
            raise
        raise Refused(f"The page refused this lookup (invalid CSS selector?): {exc}") from None
    if found.get("covered_by"):
        raise Refused(f"Not clicked: covered by {found['covered_by']}. Close that banner or dialog first "
                      "(browser_wait dismiss_consent=true, or browser_press Escape), then retry.")
    if not found.get("element"):
        hint = "pass nth" if found.get("count") else "check it with browser_console, or scroll/wait if it loads late"
        return {"success": False, "error": f"Not clicked: {found.get('count', 0)} visible matches, {hint}.",
                "candidates": found.get("candidates") or []}
    data = browser.post("click", {"selector": f"[{_CLICK_MARK}]:visible"})
    return {"clicked": found["element"], "url": data.get("url", "")}


# ---- Sites ----

_SEARCH_URLS = {
    "google": "https://www.google.com/search?q={}",
    "youtube": "https://www.youtube.com/results?search_query={}",
    "reddit": "https://www.reddit.com/search.json?q={}&limit=25",
    "reddit_subreddit": "https://www.reddit.com/r/{}.json?limit=25",
    "wikipedia": "https://{language}.wikipedia.org/wiki/Special:Search?search={}",
    "amazon": "https://www.{amazon}/s?k={}",
    "twitter": "https://twitter.com/search?q={}",
    "linkedin": "https://www.linkedin.com/search/results/all/?keywords={}",
    "instagram": "https://www.instagram.com/explore/tags/{}",
    "tiktok": "https://www.tiktok.com/search?q={}",
    "spotify": "https://open.spotify.com/search/{}",
    "twitch": "https://www.twitch.tv/search?term={}",
    "yelp": "https://www.yelp.com/search?find_desc={}",
    "netflix": "https://www.netflix.com/search?q={}",
}  # the sites of camofox-browser's own search macros (lib/macros.js)


def _language(services: Services) -> str:
    """The language Hermes answers in, without its region."""
    code = str(services.host_settings.get("display.language") or "en").replace("_", "-").split("-")[0].lower()
    return code if code.isascii() and code.isalpha() else "en"


@_tool(emoji="🔎")
def browser_search(
    call: ToolCall,
    site: Literal["google", "youtube", "reddit", "reddit_subreddit", "wikipedia", "amazon", "twitter", "linkedin",
                  "instagram", "tiktok", "spotify", "twitch", "yelp", "netflix"],
    query: Annotated[str, Field(min_length=1, description="For reddit_subreddit, the subreddit name.")],
):
    """Search a site in the Camofox browser and return the results page (like browser_navigate). For an ordinary web
    search, prefer the web search tool, which is cheaper; use this for sites that block it or need the browser (Google
    results as a person sees them, YouTube, Reddit, Amazon, LinkedIn...). reddit and reddit_subreddit return Reddit's
    JSON (compact)."""
    url = _SEARCH_URLS[site].format(quote(query, safe=""), language=_language(call.services),
                                    amazon=str(call.services.settings.get("amazon_domain") or "amazon.com"))
    result = call.services.tools.call("browser_navigate", {"url": url})
    if not isinstance(result, dict):
        raise Refused("browser_navigate gave no readable answer.")
    return result if "success" in result else {"success": "error" not in result, **result}


_TRANSCRIPT_CHARS = 30_000


@_tool(emoji="📺")
def browser_youtube_transcript(
    call: ToolCall,
    url: Annotated[str, Field(min_length=1, description="youtube.com/watch, youtu.be, shorts or embed URL.")],
    language: Annotated[str, Field(description="Caption language code. Default: the language Hermes answers in.")] = "",
):
    """Get the captions of a YouTube video as timestamped text, without opening the browser or downloading audio. Tries
    the requested language, then English. Use it to know what a video says before (or instead of) watching it."""
    target = call.services.policy.check_navigation(url)
    if target.get("error") or not target.get("url"):
        raise Refused(target.get("error") or "Give a YouTube video URL.")
    url = target["url"]
    # The server only looks for "youtu.be/<id>" somewhere in the URL, then may open it as it stands.
    if not f".{urlsplit(url).hostname}".endswith((".youtube.com", ".youtu.be")):
        raise Refused("Only youtube.com and youtu.be URLs.")
    server, fallback = Server(call.services), None
    for code in dict.fromkeys([language.strip() or _language(call.services), "en"]):
        data = server.post("/youtube/transcript", {"url": url, "languages": [code]}, 180)
        if data.get("status") != "ok" or not data.get("transcript"):
            continue
        # No title = the server fell back to reading the page, which may return any caption track under the
        # requested language code: trust it only when yt-dlp found nothing in either language.
        if data.get("video_title"):
            break
        fallback = fallback or data
    else:
        data = fallback
    if not data:
        raise Refused("No captions for this video.")
    titled, text = bool(data.get("video_title")), call.services.redaction.redact(data["transcript"])
    result = {"title": data.get("video_title") or "", "video_id": data.get("video_id"),
              "language": data.get("language") if titled else "unknown", "transcript": text[:_TRANSCRIPT_CHARS]}
    if len(text) > _TRANSCRIPT_CHARS:
        saved, *_ = files.save(call.services, {"filename": f"youtube-{data.get('video_id') or 'video'}.txt"}, [text.encode()])
        result.update(files.located(call.services, saved, "full_transcript"))
    if not titled:
        result["note"] = "Captions read from the page: their language may differ from the one asked."
    return result
