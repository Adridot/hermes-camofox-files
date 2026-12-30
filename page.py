"""What a window shows: snapshots, and the official browser_* actions replayed on another window.

The camofox plugin only acts on the tab it opened. While another window is current, the middleware answers
its tools from here, on that window."""

import json
from collections.abc import Mapping

from hermes_sdk import Services

from .server import Browser, Refused

_TAIL = 5000  # the server repeats the end of a long page after every window (its lib/snapshot.js)
_SCROLLS = 5  # as the camofox plugin does for one browser_scroll


def _units(text: str) -> int:
    """Length as the server counts it, in UTF-16 code units."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _window(data: dict, offset: int) -> tuple[str, bool]:
    """The tree from ``offset`` on, as far as the server sent it, and whether more follows."""
    text, total = data.get("snapshot") or "", data.get("totalChars")
    if data.get("hasMore"):
        return text.partition("\n[... truncated at char ")[0], True
    raw, start = text.encode("utf-16-le", "surrogatepass"), 0  # two bytes per unit
    if data.get("truncated") and total:  # the last window: its text, then the page's tail once more
        start = min(offset, total - _TAIL)
        raw, tail = raw[:-2 * (_TAIL + 1)], raw[-2 * _TAIL:]
        missing = 2 * (total - start) - len(raw)
        raw += tail[-missing:] if missing > 0 else b""
    return raw[2 * (offset - start):].decode("utf-16-le", "ignore"), False


def snapshot(services: Services, browser: Browser, offset: int = 0) -> dict:
    """One window of the accessibility tree. ``next_offset`` always falls on a line end, so a row and any
    secret in it reach the redactor whole."""
    data = browser.get("snapshot", offset=offset)
    text, more = _window(data, offset)
    limit = max(int(services.host_settings.get("browser.snapshot_threshold") or 15000), 1000)
    dropped = ""
    if offset:
        dropped, newline, text = text.partition("\n")
        dropped += newline
    whole_rows = True
    if len(text) > limit or more:
        cut = text.rfind("\n", 1, limit)
        if cut < 0:  # one row above the limit: redact it whole, show its start, continue after it
            whole_rows, cut = False, text.find("\n", 1)
            cut = len(text) if cut < 0 else cut
        more = more or cut < len(text)
        text = text[:cut]
    end = offset + _units(dropped + text)
    text = services.redaction.redact(text)
    result = {"snapshot": text if whole_rows else text[:limit], "element_count": data.get("refsCount", 0)}
    browser.unread = False
    if more:
        result["next_offset"] = end
    return result


def replay(services: Services, browser: Browser, name: str, args: Mapping) -> dict:
    """The official tool's effect and answer, on the current window."""
    match name:
        case "browser_snapshot":
            return {"success": True, **snapshot(services, browser, max(int(args.get("offset") or 0), 0))}
        case "browser_click":
            ref = str(args.get("ref", "")).lstrip("@")
            return {"success": True, "clicked": ref, "url": browser.post("click", {"ref": ref}).get("url", "")}
        case "browser_type":
            ref, text = str(args.get("ref", "")).lstrip("@"), str(args.get("text", ""))
            try:
                browser.post("type", {"ref": ref, "text": text})
            except Exception as exc:  # the server may echo what was typed
                raise Refused(str(exc).replace(text, "[typed text]") if text else str(exc)) from None
            return {"success": True, "typed": text, "element": ref}
        case "browser_press":
            browser.post("press", {"key": str(args.get("key", ""))})
            return {"success": True, "pressed": args.get("key", "")}
        case "browser_scroll":
            direction = args.get("direction", "down")
            if direction not in ("up", "down"):
                raise Refused("direction must be 'up' or 'down'.")
            for _ in range(_SCROLLS):
                browser.post("scroll", {"direction": direction})
            return {"success": True, "scrolled": direction}
        case "browser_back":
            return {"success": True, "url": browser.post("back").get("url", "")}
        case "browser_console" if args.get("expression"):
            setting = services.host_settings.get
            if setting("browser.restrict_evaluate") and not setting("browser.allow_unsafe_evaluate"):
                raise Refused("browser.restrict_evaluate is on: JavaScript is not evaluated in a followed window.")
            result = browser.post("evaluate", {"expression": args["expression"]}).get("result")
            if isinstance(result, str):
                try:
                    result = json.loads(result)
                except ValueError:
                    pass
            return {"success": True, "result": result, "result_type": type(result).__name__}
    back = (f"Go back with browser_tabs action=switch tab_id={browser.home}, or open this window's URL"
            if browser.home else "Open the page you need")
    raise Refused(f"{name} only works in the session's main window, and another window is current. "
                  f"{back} with browser_navigate.")
