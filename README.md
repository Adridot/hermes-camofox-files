# camofox-files

File upload and download for the [Camofox](https://github.com/NousResearch/hermes-official-plugins/tree/main/camofox)
browser plugin of Hermes Agent, plus cheaper ways to read a page. It adds these tools to the `camofox` toolset:

- **`browser_upload_file(path, ref?)`** attaches a file to the file input of the current page, or to the
  picker the element `ref` opens. Submit the form with `browser_click` as usual.
- **`browser_get_downloads(current_pdf?)`** saves what the tab downloaded (after a click on a download link)
  into `cache/documents` and returns the paths, which the agent can read or send back with `MEDIA:<path>`.
  Each download is returned once per session. `current_pdf: true` first captures the PDF the tab displays
  in the viewer, the common case of an invoice link that opens instead of downloading.
  When an action opens another window, the result includes downloads from both windows and gives
  their `tab_id`. For an `in_progress` file, poll without repeating the click or `current_pdf`.
  A `failed` entry distinguishes capture, listing and transfer. Retry a retryable transfer once
  from the same tab with `browser_get_downloads`; later actions do not replay it. A successful file can coexist with a failure
  in the other window. Concurrent polls in one session share the same saved IDs.
  The `limits` object shows service limits when provided and the local `collectorArtifactBytes`.
  A missing binary response (404) permits a bounded inline fallback, with size and SHA-256
  checks before saving each file. An authorization denial never enables this fallback.

- **`browser_tabs(action, tab_id?, url?)`** handles the windows of the session. camofox-browser registers
  every popup (`window.open`, `target=_blank`, one opened by hand over VNC) under the opener's session, but
  the official plugin only drives the tab it opened. With this plugin, each `browser_*` call first and last
  looks for a window it has not seen: it becomes the current tab and the result carries `new_window`
  (its URL and the `previous_tab_id`). After a window change (followed, `switch`, `open` or `close`), actions are
  refused until `browser_snapshot` has run, because refs are numbered per window. Reads and
  `browser_get_downloads` stay available. `list` shows the session's windows, `switch` goes back to one and
  brings it to the front, `open` loads a URL in a second tab without leaving the current page (a live chat
  stays open), `close` closes one.

- **`browser_click_css(selector?, text?, nth?)`** clicks a visible element the snapshot gives no ref to: a `<div>`
  acting as a button, an `<a>` without `href`, a calendar arrow. It looks the element up first, so nothing is
  clicked when it is missing, ambiguous (the candidates are listed, `nth` picks one) or covered by a banner.

- **`browser_http_login(handle, url?)`** signs in to a site that uses the browser's own login window (HTTP Basic
  or Digest), which Camofox cancels and `browser_vault fill` cannot see. It sends a login saved in the vault from
  inside the page, only on the exact origin it was saved for, then opens the page; Firefox keeps the login until
  the browser restarts. The password goes through `browser_vault`'s own secret path and is never returned.

Reading tools, for routes of camofox-browser the official plugin does not call. Each answers with far fewer
tokens than a full `browser_snapshot`:

- **`browser_links(contains?, offset?, limit?)`**: the page's links (text and URL), filtered and paginated.
- **`browser_actionables(limit?)`**: only what can be clicked or filled, with refs (`/tabs/<id>/actionables`).
- **`browser_table_rows(table_id?, offset?)`**: without `table_id`, the page's data tables (headers, row count,
  first rows); with it, clean rows page by page (`/tabs/<id>/tables/<id>/rows`).
- **`browser_extract(fields)`**: `{"name": "ref"}` → the text of those elements as one JSON object
  (`/tabs/<id>/extract`).
- **`browser_wait(selector?, state?, timeout_s?, dismiss_consent?)`** waits for the page to settle or for a
  selector to become visible, hidden, attached or detached on 1.20+. A timeout leaves the tab available.
  When a navigation starts a direct download, use `browser_get_downloads` on that tab to collect it.
- **`browser_search(site, query)`**: opens a site's search results (Google, YouTube, Reddit JSON, Wikipedia,
  Amazon...), the server's search macros with Wikipedia and Amazon in French.
- **`browser_youtube_transcript(url, language?)`**: a video's captions as timestamped text, through the
  server's YouTube plugin (yt-dlp). Tries the language asked, then English.

The file tools use the camofox-browser routes `/tabs/<id>/upload`, `/tabs/<id>/downloads` and
`/tabs/<id>/fetch-current-resource` (camofox-browser 1.19.0 or later), on the same tab and session as the
other `browser_*` tools. They were proposed for the official plugin
([hermes-official-plugins#665](https://github.com/NousResearch/hermes-official-plugins/pull/665)) and kept
out of it so the official toolset stays small: install this plugin only if your agent fills forms or
fetches documents.

## Install

```bash
hermes plugins install camofox-files
```

The official `camofox` plugin must be installed and enabled, with `CAMOFOX_URL` set.

## Setup

Downloads need nothing more. Upload needs a folder shared with the Camofox server, because the server
only reads files from its own `CAMOFOX_UPLOADS_DIR`:

```bash
docker run -d -p 9377:9377 \
  -v ~/camofox/uploads:/data/uploads:ro -e CAMOFOX_UPLOADS_DIR=/data/uploads \
  ghcr.io/jo-inc/camofox-browser
```

```yaml
# config.yaml
browser:
  camofox:
    uploads_dir: ~/camofox/uploads      # the folder as Hermes sees it
    server_uploads_dir: /data/uploads   # the same folder as the server sees it (Docker); omit when identical
```

`browser_upload_file` is offered only once `uploads_dir` is set.

## What it reads and writes

- **Network:** only the Camofox server at `CAMOFOX_URL`, through the camofox plugin's own client
  (same API key, same transport rules). Nothing else.
- **Upload sources:** only files under a Hermes cache folder (`cache/documents`, `cache/images`, ...) or
  under `uploads_dir`. Any other path is refused after `realpath`, symlinks included, so a page cannot talk
  the agent into uploading `.env` or `~/.ssh`. With the Docker terminal backend, `/root/.hermes/cache/...`
  paths are mapped back to the host.
- **Writes:** a copy of each uploaded cache file in `uploads_dir/hermes-upload-<id>/`, removed after
  24 hours (the page may read the file only when the form is sent); downloads in `cache/documents`, never
  overwriting an existing file, with unsafe characters in the server-given filename replaced.
- **Vault:** `browser_http_login` alone resolves a saved login, through the internal guards of core's
  `browser_vault` (origin check, pinned tab, redaction, loopback or HTTPS transport).
- **Coupling:** the tools run on the camofox plugin's tab session through its internal helpers (tested
  with camofox 1.2.5; 1.2.4 or later is required, earlier versions return snapshots in another form). If the camofox plugin is missing or inactive, the tools report it and do nothing. If
  a future camofox release registers tools with the same names, this plugin stands down.

## Tests

```bash
python tests/test_camofox_files.py   # with hermes-agent on sys.path, or: pytest tests
```

## License

MIT
