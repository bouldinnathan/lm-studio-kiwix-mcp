# LM Studio ↔ Kiwix bridge

[![tests](https://github.com/bouldinnathan/lm-studio-kiwix-mcp/actions/workflows/tests.yml/badge.svg)](https://github.com/bouldinnathan/lm-studio-kiwix-mcp/actions/workflows/tests.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![python: 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/)

This project exposes a local Kiwix HTTP server to LM Studio as a read-only MCP server. It uses only Python's standard library and provides four tools:

- `kiwix_status`
- `kiwix_list_books`
- `kiwix_search`
- `kiwix_get_article`

The default endpoint is `http://127.0.0.1:8080`.

`kiwix_search` is intentionally a one-step tool: it searches, tries Kiwix's
title index if full-text search has no match, and reads up to two matching
articles. A successful result has `retrieval_status: "source_text_ready"` and
the actual offline text in `article_sources`. The model should answer from that
text and cite the included Kiwix URL; it does not need to call
`kiwix_get_article` separately.

## Install

Requires Python 3.9 or newer. There are no third-party dependencies.

```bash
git clone https://github.com/bouldinnathan/lm-studio-kiwix-mcp.git
cd lm-studio-kiwix-mcp
```

## Configure LM Studio

Start Kiwix Desktop's local server first. In Kiwix Desktop, open the **Local Kiwix server** dialog and select **Start Kiwix server**. Its port should match the bridge port.

Then install the LM Studio entry:

```bash
python3 configure_lm_studio.py
```

This safely merges a `kiwix` entry into `~/.lmstudio/mcp.json` and backs up an existing file. Restart LM Studio if the tools do not appear immediately, then enable the `kiwix` MCP in the Program sidebar for your chat.

Try this prompt:

> Search my offline Kiwix library for the history of the Internet and summarize the best article with its Kiwix source URL.

For a strict source-only test, use:

> Use only my offline Kiwix library. Search Wikipedia for pottery, summarize the retrieved article, and cite its Kiwix URL. If no article source text is retrieved, report the retrieval status instead of answering from memory.

After changing `kiwix_mcp.py`, restart LM Studio or disable and re-enable the
`kiwix` MCP server so LM Studio reloads the process and tool descriptions.

## Change the port

Rerun the configurator with the new port:

```bash
python3 configure_lm_studio.py --port 9090
```

Set the same port in Kiwix Desktop. You can also edit `KIWIX_PORT` directly in LM Studio's `mcp.json`.

For Kiwix on another machine or under a URL prefix:

```bash
python3 configure_lm_studio.py --base-url http://192.168.1.50:8080/kiwix
```

## Verify

Check Kiwix without opening LM Studio:

```bash
python3 kiwix_mcp.py --check
```

Use a different port for a one-off check:

```bash
python3 kiwix_mcp.py --port 9090 --check
```

### Kiwix reports books but shows no tiles

The graphical Kiwix catalog is JavaScript-driven. If its heading reports the
right book count but the tiles are blank, test the server-rendered catalog:

```text
http://127.0.0.1:8080/nojs
```

Then test the catalog API used by this bridge:

```text
http://127.0.0.1:8080/catalog/v2/entries?count=2
```

If both show books, the archives and bridge are healthy. Clear the site data
for `127.0.0.1:8080`, remove any URL fragment after `#`, and hard-refresh the
graphical page. Browser script blockers can also prevent the tiles from being
inserted.

Run the test suite:

```bash
python3 -m unittest discover -s tests -v
```

## Configuration variables

LM Studio passes these values to the bridge from its `mcp.json` entry:

| Variable | Default | Purpose |
| --- | --- | --- |
| `KIWIX_HOST` | `127.0.0.1` | Kiwix server host |
| `KIWIX_PORT` | `8080` | Kiwix server port |
| `KIWIX_SCHEME` | `http` | `http` or `https` |
| `KIWIX_BASE_URL` | unset | Full endpoint; overrides host, port, and scheme |
| `KIWIX_DEFAULT_LANGUAGE` | `eng` | Default full-text search language |
| `KIWIX_TIMEOUT` | `10` | HTTP timeout in seconds |

The bridge only performs read-only HTTP requests. Article fetching is restricted to `/content/` and `/raw/` URLs on the configured Kiwix origin.

## License

[MIT](LICENSE)
