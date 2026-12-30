"""Files in and out of the page: upload staging, and downloads saved under the Hermes cache."""

import hashlib
import os
import re
import shutil
import time
import unicodedata
import uuid
from pathlib import Path
from urllib.parse import quote

import requests

from hermes_sdk import Services

from .server import Browser, Refused

_STAGING_PREFIX = "hermes-upload-"
_STAGING_TTL_S = 24 * 3600
_UNSAFE_FILENAME = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]')
_DEFAULT_LIMIT = 1024 ** 3
# Hermes cache folders and their older names, where received and generated files live.
_CACHE = ("cache/documents", "document_cache", "cache/images", "image_cache", "cache/audio", "audio_cache",
          "cache/videos", "video_cache", "cache/screenshots", "browser_screenshots", "cache/generated", "images")


def uploads_dirs(services: Services) -> tuple[str, str]:
    """The folder the server reads uploads from (its CAMOFOX_UPLOADS_DIR), as Hermes then as the server
    sees it; empty while ``uploads_dir`` is unset."""
    local = str(services.settings.get("uploads_dir") or "").strip()
    if not local:
        return "", ""
    local = os.path.normpath(os.path.expanduser(local))
    return local, str(services.settings.get("server_uploads_dir") or "").strip() or local


def _upload_source(services: Services, path: str, uploads_dir: str) -> str:
    """Host path of a file the agent may attach. Only Hermes cache folders and the uploads folder count,
    so a page cannot talk the agent into sending ``.env`` or ``~/.ssh``."""
    host, roots = os.path.expanduser(path), [uploads_dir]
    for name in _CACHE:
        root = str(services.profile_home / name)
        roots.append(root)
        try:
            seen = services.policy.cache_path(root).rstrip("/")  # what a sandboxed terminal calls it
        except ValueError:  # this folder is not mounted there
            continue
        if seen != root and path.startswith(seen + "/"):
            host = root + path[len(seen):]
    host = os.path.realpath(host)
    if not any(host.startswith(os.path.realpath(root) + os.sep) for root in roots):
        raise Refused("path must be a file under the Hermes cache (cache/documents, cache/images, ...) "
                      "or this plugin's uploads_dir")
    if not os.path.isfile(host):
        raise Refused(f"File not found: {path}")
    return host


def stage_upload(services: Services, path: str) -> str:
    """The server-side path of the file, copied into a fresh ``hermes-upload-<id>/`` when it lives outside
    the uploads folder. Copies are kept 24 h: the page may read the file only when the form is sent."""
    local, server = uploads_dirs(services)
    if not local:
        raise Refused("File upload is off: set uploads_dir in this plugin's settings to the folder the "
                      "Camofox server reads uploads from (its CAMOFOX_UPLOADS_DIR).")
    source, real_dir = _upload_source(services, path, local), os.path.realpath(local)
    if not os.path.isdir(real_dir):
        raise Refused(f"uploads_dir does not exist: {local}")
    if not source.startswith(real_dir + os.sep):
        for entry in os.scandir(real_dir):
            if (entry.name.startswith(_STAGING_PREFIX) and entry.is_dir(follow_symlinks=False)
                    and time.time() - entry.stat(follow_symlinks=False).st_mtime > _STAGING_TTL_S):
                shutil.rmtree(entry.path, ignore_errors=True)
        staging = os.path.join(real_dir, _STAGING_PREFIX + uuid.uuid4().hex[:12])
        os.mkdir(staging)
        source = shutil.copyfile(source, os.path.join(staging, os.path.basename(source)))
    return server.rstrip("/") + "/" + os.path.relpath(source, real_dir).replace(os.sep, "/")


class _DownloadError(ValueError):
    """Local diagnostic with no response bodies, filenames or signed URLs."""


class _TooLarge(_DownloadError):
    """Asking again for the same capture cannot change the byte limit."""


def _limit(services: Services) -> int:
    value = services.settings.get("max_download_bytes")
    return value if type(value) is int and value > 0 else _DEFAULT_LIMIT


def _filename(name: object) -> str:
    text = unicodedata.normalize("NFC", str(name or "").encode("utf-8", "replace").decode())
    text = _UNSAFE_FILENAME.sub("_", text).strip().lstrip(". ") or "download"
    stem, ext = os.path.splitext(text)
    if len(ext.encode()) > 20:
        stem, ext = text, ""
    return stem.encode()[:200 - len(ext.encode())].decode("utf-8", "ignore") + ext  # room for a suffix


def _folder(home: Path) -> Path:
    legacy = home / "document_cache"  # Hermes keeps using it while it holds files
    return legacy if legacy.is_dir() and any(legacy.iterdir()) else home / "cache" / "documents"


def save(services: Services, item: dict, chunks) -> tuple[Path, int, str]:
    """Stream into a new private file, and keep it only when it matches the server's size and digest."""
    maximum, folder = _limit(services), _folder(services.profile_home)
    folder.mkdir(parents=True, exist_ok=True)
    name = _filename(item.get("filename") or item.get("suggestedFilename"))
    stem, ext = os.path.splitext(name)
    for candidate in (name, f"{stem}-{uuid.uuid4().hex[:8]}{ext}"):
        target = folder / candidate
        try:
            descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        try:
            count, digest = 0, hashlib.sha256()
            with os.fdopen(descriptor, "wb") as handle:
                for chunk in chunks:
                    count += len(chunk)
                    if count > maximum:
                        raise _TooLarge("The download exceeds the configured byte limit.")
                    digest.update(chunk)
                    handle.write(chunk)
            if ((item.get("bytes") is not None and count != item["bytes"])
                    or (item.get("sha256") and digest.hexdigest() != item["sha256"])):
                raise _DownloadError("The bytes received differ from what the browser captured.")
            return target, count, digest.hexdigest()
        except BaseException:
            target.unlink(missing_ok=True)
            raise
    raise FileExistsError(f"Could not pick a free name for {name}")


def located(services: Services, path: Path, key: str = "path") -> dict:
    """Where the agent finds a saved file. A sandboxed terminal may not have the cache folder mounted: the file is
    saved all the same, so give its host path and say so."""
    try:
        return {key: services.policy.cache_path(str(path))}
    except ValueError:
        return {key: str(path), f"{key}_note": "Saved on the Hermes host. The sandboxed terminal cannot read this path."}


def _failure(stage: str, exc: Exception) -> dict:
    """The failed step, without request URLs, response text or credentials."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(exc, _DownloadError):
        message = str(exc)
    elif status is not None:
        message = f"HTTP {status} during download {stage}."
    else:
        message = f"Download {stage} failed ({type(exc).__name__})."
    failure = {"stage": stage, "error": message, "retryable": status not in (401, 403) and not isinstance(exc, _TooLarge)}
    if failure["retryable"]:
        failure["hint"] = "Keep the tab. Retry browser_get_downloads once, without current_pdf or another click."
    elif isinstance(exc, _TooLarge):
        failure["hint"] = "Report the limit to the user (max_download_bytes in this plugin's settings)."
    else:
        failure["hint"] = "Access denied. Do not retry or use another route."
    return failure


def _collect_tab(services: Services, browser: Browser, tab: str, automatic: bool) -> dict:
    """This window's new completed downloads, each returned once (the server keeps one 15 min), and the
    state of the others. ``automatic``: a transfer that already failed waits for an explicit call."""
    saved = browser.saved
    out: dict[str, list] = {"files": [], "in_progress": [], "failed": []}
    for item in browser.get("downloads", tab).get("downloads") or []:
        ident = str(item.get("id") or "")
        if not ident or ident in saved or (automatic and ident in browser.retry):
            continue
        filename = item.get("filename") or item.get("suggestedFilename") or ""
        if item.get("failure") or item.get("state") == "failed":
            saved.add(ident)
            out["failed"].append({
                "filename": filename, "stage": "capture", "retryable": False,
                "error": str(item.get("failure") or "failed"),
                "hint": "Click the download link again once. If it still fails, look for a direct link, then tell "
                        "the user what failed."})
        elif item.get("state") != "completed":
            out["in_progress"].append(filename)
        else:
            try:
                if isinstance(item.get("bytes"), int) and item["bytes"] > _limit(services):
                    raise _TooLarge("The download exceeds the configured byte limit.")
                with browser.server.request(
                        "GET", browser.path(f"downloads/{quote(ident, safe='')}/content", tab),
                        params={"userId": browser.user}, stream=True, timeout=(15, 120)) as response:
                    path, count, digest = save(services, item, response.iter_content(chunk_size=1024 * 1024))
            except Exception as exc:
                failure = _failure("transfer", exc)
                (browser.retry if failure["retryable"] else saved).add(ident)
                out["failed"].append({"filename": filename, **failure})
                continue
            saved.add(ident)
            out["files"].append({**located(services, path), "filename": path.name, "bytes": count,
                                 "sha256": digest, "mime_type": item.get("mimeType", ""), "url": item.get("url", "")})
    return out


def collect(services: Services, browser: Browser, *, automatic: bool) -> dict:
    """New downloads of the current window and of the followed ones, even when one of them fails. An empty
    mapping when there is nothing to say."""
    result: dict = {}
    # A click returning its file and an explicit call can race on one task.
    with browser.lock:
        for tab in dict.fromkeys([browser.current, *browser.follow]):
            try:
                found = _collect_tab(services, browser, tab, automatic)
            except (requests.RequestException, ValueError) as exc:
                found = {"files": [], "in_progress": [], "failed": [_failure("listing", exc)]}
            if found["in_progress"] or any(entry["retryable"] for entry in found["failed"]):
                browser.follow.add(tab)
            elif found["files"] or found["failed"]:
                browser.follow.discard(tab)
            for key, entries in found.items():
                if entries:
                    result.setdefault(key, []).extend(
                        entries if key == "in_progress" else [{**entry, "tab_id": tab} for entry in entries])
    if "in_progress" in result:
        result["note"] = "Some downloads are still running: call browser_get_downloads again shortly."
    return services.redaction.redact_value(result) if result else {}
