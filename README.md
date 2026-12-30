# camofox-files

File upload and download for the [Camofox](https://github.com/NousResearch/hermes-official-plugins/tree/main/camofox)
browser plugin of Hermes Agent, plus popup and tab handling and cheaper ways to read a page. It is written on
`hermes_sdk` and adds these tools to the `camofox` toolset.

## Files

- **`browser_upload_file(path, ref?, nth?)`** attaches a file to the file field of the current page, or to the
  picker the element `ref` opens. With several file fields, nothing is attached: they are listed, and `nth` picks one.
  Submit the form with `browser_click` as usual.
- **`browser_get_downloads(current_pdf?)`** saves what the browser downloaded into `cache/documents` and returns
  the paths, which the agent can read or send back with `MEDIA:<path>`. A click that starts a download already
  returns it under `downloads`; each file is returned once. `current_pdf: true` first captures the PDF the window
  displays, the common case of an invoice link that opens instead of downloading. A file still `in_progress` is
  collected by calling the tool again, without another click. A `failed` entry names the step (capture, listing or
  transfer) and says whether to retry.

## Windows

- **`browser_tabs(action, tab_id?, url?)`**: `list` shows the session's windows, `switch` goes back to one and brings
  it to the front, `open` loads a URL in a second tab without leaving the current page (a live chat stays open),
  `close` closes one.

camofox-browser registers every popup (`window.open`, `target=_blank`, one opened by hand over VNC) under its opener's
session, but the official plugin only drives the tab it opened. With this plugin, a new window becomes the current one
and the result of the action carries `new_window` (its URL and the `previous_tab_id`). Snapshot, click, type, press,
scroll, back and console then act on it. After a window change, actions are refused until `browser_snapshot` has run,
because refs are numbered per window. `browser_vision`, `browser_get_images` and `browser_vault` only work in the main
window: elsewhere they say so and give the way back.

## Reading and clicking

Each reading tool answers with far fewer tokens than a full `browser_snapshot`:

- **`browser_links(contains?, offset?, limit?)`**: the page's links (text and URL), filtered and paginated.
- **`browser_actionables(limit?)`**: only what can be clicked or filled, with refs.
- **`browser_table_rows(table_id?, offset?)`**: without `table_id`, the page's data tables (headers, row count,
  first rows); with it, clean rows page by page.
- **`browser_extract(fields)`**: `{"name": "ref"}` gives the text of those elements as one JSON object.
- **`browser_wait(selector?, state?, timeout_s?, dismiss_consent?)`** waits for the page to settle, or for a selector to
  become visible, hidden, attached or detached (camofox-browser 1.20 or later). A timeout leaves the tab open.
- **`browser_click_css(selector?, text?, nth?)`** clicks a visible element the snapshot gives no ref to: a `<div>`
  acting as a button, an `<a>` without `href`, a calendar arrow. Nothing is clicked when it is missing, ambiguous (the
  candidates are listed, `nth` picks one) or covered by a banner.

## Sites

- **`browser_search(site, query)`** opens the results page of a site in the browser: Google, YouTube, Reddit, Wikipedia,
  Amazon, LinkedIn and the others camofox-browser has a search macro for. Wikipedia follows `display.language`.
- **`browser_youtube_transcript(url, language?)`** returns a video's captions with timestamps, without opening a tab. It
  tries the requested language (default: `display.language`), then English. Long ones are also saved in full to
  `cache/documents`.

## Install

```bash
hermes plugins install camofox-files
```

It needs Hermes 1.1.0 or later, the official `camofox` plugin installed and enabled, `CAMOFOX_URL` set, and
camofox-browser 1.19.0 or later (1.20.0 for `browser_wait` selectors and for files a page builds itself, `blob:`).

## Settings

Downloads need none. Upload needs a folder shared with the Camofox server, because the server only reads files from its
own `CAMOFOX_UPLOADS_DIR`:

```bash
docker run -d -p 9377:9377 \
  -v ~/camofox/uploads:/data/uploads:ro -e CAMOFOX_UPLOADS_DIR=/data/uploads \
  ghcr.io/jo-inc/camofox-browser
```

```yaml
# config.yaml
plugins:
  entries:
    camofox-files:
      settings:
        uploads_dir: ~/camofox/uploads      # the folder as Hermes sees it
        server_uploads_dir: /data/uploads   # the same folder as the server sees it (Docker); omit when identical
        # amazon_domain: amazon.co.uk       # default amazon.com
        # max_download_bytes: 1073741824    # default 1 GiB
        # user_id: ...                      # only if browser.camofox.user_id is set in config.yaml: the same value,
        # session_key: ...                  # and browser.camofox.session_key (their CAMOFOX_* variables are read as is)
```

`browser_upload_file` is offered only once `uploads_dir` is set.

## What it reads, writes and changes

- **Network:** only the Camofox server at `CAMOFOX_URL`, with `CAMOFOX_API_KEY` when set. That server opens the pages, and
  for `browser_youtube_transcript` it contacts YouTube.
- **Upload sources:** only files under a Hermes cache folder (`cache/documents`, `cache/images`, ...) or under
  `uploads_dir`. Any other path is refused after `realpath`, symlinks included, so a page cannot talk the agent into
  uploading `.env` or `~/.ssh`. Paths as a sandboxed terminal sees them are mapped back to the host.
- **Writes:** a copy of each uploaded cache file in `uploads_dir/hermes-upload-<id>/`, removed by a later upload once it
  is 24 hours old (the page may read the file only when the form is sent); downloads in `cache/documents`, checked
  against the server's size and SHA-256, never overwriting a file, with unsafe characters in their names replaced.
- **Page scripts:** `browser_click_css` and `browser_upload_file` run a fixed script in the page. It marks the chosen
  element with a `data-hermes-*` attribute, and choosing among several file fields goes through a temporary hidden one.
- **Official tools:** a `tool_execution` middleware runs around the `browser_*` tools. It adds `new_window` and `downloads`
  to their results, refuses an action after a window change until `browser_snapshot` has run, and answers them itself
  while a window other than the main one is current. It patches nothing and imports nothing from Hermes or from the
  camofox plugin.
- **Finding the tab:** the camofox plugin does not publish the tab it uses. This plugin derives the same user id and
  session key from the profile and the task (tested with camofox 1.2.5) and asks the server for their tabs. If a later
  camofox release changes that derivation, the tools answer "No browser session" and the official ones are untouched.

## Tests

```bash
pytest tests   # with a hermes-agent checkout (1.1.0 or later) on the Python path
```

## License

MIT
