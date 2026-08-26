from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import configure_lm_studio
from kiwix_mcp import (
    KiwixClient,
    KiwixError,
    MCPServer,
    MODERN_PROTOCOL_VERSION,
    html_to_text,
    parse_catalog,
    parse_search_results,
)


CATALOG_XML = b'''<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/terms/"
      xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
  <opensearch:totalResults>2</opensearch:totalResults>
  <entry>
    <id>urn:uuid:abc-123</id><title>Wikipedia</title><summary>An encyclopedia</summary>
    <language>eng</language><name>wikipedia_en_all</name><category>wikipedia</category>
    <articleCount>42</articleCount><dc:issued>2026-02</dc:issued>
    <link type="text/html" href="http://127.0.0.1:8080/content/wikipedia_en_all" />
  </entry>
</feed>'''

SEARCH_XML = b'''<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
  <channel>
    <opensearch:totalResults>1</opensearch:totalResults>
    <opensearch:startIndex>0</opensearch:startIndex>
    <item>
      <title>Internet</title>
      <link>/content/wikipedia_en_all/Internet</link>
      <description>The &lt;b&gt;Internet&lt;/b&gt; is global...</description>
      <book><title>Wikipedia</title></book><wordCount>1200</wordCount>
    </item>
  </channel>
</rss>'''

EMPTY_SEARCH_XML = b'''<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
  <channel>
    <opensearch:totalResults>0</opensearch:totalResults>
    <opensearch:startIndex>0</opensearch:startIndex>
  </channel>
</rss>'''

ARTICLE_HTML = b"<html><body><main><h1>Internet</h1><p>The Internet is a global network.</p></main></body></html>"

POTTERY_SUGGESTIONS = json.dumps([
    {"value": "Pottery", "label": "Pottery", "kind": "path", "path": "A/Pottery"},
    {"value": "pottery ", "label": "containing pottery", "kind": "pattern"},
]).encode()

EMPTY_PAGED_CATALOG_XML = b'''<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
  <opensearch:totalResults>2</opensearch:totalResults>
</feed>'''


class FakeHeaders(dict):
    def get(self, key: str, default: str = "") -> str:
        return super().get(key, default)


class FakeResponse:
    def __init__(self, data: bytes, url: str, content_type: str) -> None:
        self._data = data
        self._url = url
        self.headers = FakeHeaders({"Content-Type": content_type})

    def read(self, size: int = -1) -> bytes:
        return self._data[:size] if size >= 0 else self._data

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class QueueOpener:
    def __init__(self, *responses: FakeResponse) -> None:
        self.responses = list(responses)
        self.requests = []

    def open(self, request, timeout=0):
        self.requests.append((request, timeout))
        return self.responses.pop(0)


class ParsingTests(unittest.TestCase):
    def test_catalog(self) -> None:
        books, total = parse_catalog(CATALOG_XML)
        self.assertEqual(total, 2)
        self.assertEqual(books[0]["id"], "abc-123")
        self.assertEqual(books[0]["name"], "wikipedia_en_all")
        self.assertEqual(books[0]["article_count"], 42)

    def test_search_results(self) -> None:
        result = parse_search_results(SEARCH_XML, "http://127.0.0.1:8080")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["results"][0]["url"], "http://127.0.0.1:8080/content/wikipedia_en_all/Internet")
        self.assertEqual(result["results"][0]["snippet"], "The Internet is global...")

    def test_html_to_text_skips_scripts(self) -> None:
        value = html_to_text("<h1>Hello</h1><script>bad()</script><p>World &amp; friends</p>")
        self.assertEqual(value, "Hello\nWorld & friends")


class ClientTests(unittest.TestCase):
    def test_list_books_builds_filtered_request(self) -> None:
        opener = QueueOpener(FakeResponse(CATALOG_XML, "http://127.0.0.1:8080/catalog/v2/entries", "application/atom+xml"))
        client = KiwixClient("http://127.0.0.1:8080", opener=opener)
        result = client.list_books(query="wiki", language="eng", limit=5)
        self.assertEqual(result["books"][0]["title"], "Wikipedia")
        url = opener.requests[0][0].full_url
        self.assertIn("q=wiki", url)
        self.assertIn("lang=eng", url)
        self.assertIn("count=5", url)

    def test_search_defaults_to_configured_language(self) -> None:
        opener = QueueOpener(
            FakeResponse(SEARCH_XML, "http://127.0.0.1:8080/search?format=xml", "application/xml"),
            FakeResponse(ARTICLE_HTML, "http://127.0.0.1:8080/content/wikipedia_en_all/Internet", "text/html"),
        )
        client = KiwixClient("http://127.0.0.1:8080", default_language="eng", opener=opener)
        result = client.search("internet")
        self.assertEqual(result["results"][0]["title"], "Internet")
        self.assertEqual(result["retrieval_status"], "source_text_ready")
        self.assertIn("global network", result["article_sources"][0]["text"])
        self.assertIn("books.filter.lang=eng", opener.requests[0][0].full_url)

    def test_search_resolves_logical_book_name_to_uuid(self) -> None:
        opener = QueueOpener(
            FakeResponse(CATALOG_XML, "http://127.0.0.1:8080/catalog/v2/entries?name=wikipedia_en_all", "application/atom+xml"),
            FakeResponse(SEARCH_XML, "http://127.0.0.1:8080/search?format=xml", "application/xml"),
            FakeResponse(ARTICLE_HTML, "http://127.0.0.1:8080/content/wikipedia_en_all/Internet", "text/html"),
        )
        client = KiwixClient("http://127.0.0.1:8080", opener=opener)
        result = client.search("internet", book_names=["wikipedia_en_all"])
        self.assertEqual(result["results"][0]["title"], "Internet")
        self.assertIn("name=wikipedia_en_all", opener.requests[0][0].full_url)
        self.assertIn("books.id=abc-123", opener.requests[1][0].full_url)
        self.assertNotIn("books.name", opener.requests[1][0].full_url)

    def test_search_accepts_book_id_without_catalog_lookup(self) -> None:
        opener = QueueOpener(
            FakeResponse(SEARCH_XML, "http://127.0.0.1:8080/search?format=xml", "application/xml"),
            FakeResponse(ARTICLE_HTML, "http://127.0.0.1:8080/content/wikipedia_en_all/Internet", "text/html"),
        )
        client = KiwixClient("http://127.0.0.1:8080", opener=opener)
        client.search("internet", book_ids=["2925fd0a-bd75-851c-20ff-6342dacf2a36"])
        self.assertEqual(len(opener.requests), 2)
        self.assertIn("books.id=2925fd0a-bd75-851c-20ff-6342dacf2a36", opener.requests[0][0].full_url)

    def test_empty_full_text_search_falls_back_to_title_and_reads_article(self) -> None:
        opener = QueueOpener(
            FakeResponse(CATALOG_XML, "http://127.0.0.1:8080/catalog/v2/entries?name=wikipedia_en_all", "application/atom+xml"),
            FakeResponse(EMPTY_SEARCH_XML, "http://127.0.0.1:8080/search?format=xml", "application/xml"),
            FakeResponse(POTTERY_SUGGESTIONS, "http://127.0.0.1:8080/suggest?term=pottery", "application/json"),
            FakeResponse(
                b"<html><body><h1>Pottery</h1><p>Pottery is made from clay and fired.</p></body></html>",
                "http://127.0.0.1:8080/content/wikipedia_en_all/A/Pottery",
                "text/html",
            ),
        )
        client = KiwixClient("http://127.0.0.1:8080", opener=opener)
        result = client.search("pottery", book_names=["wikipedia_en_all"])
        self.assertEqual(result["fallback_used"], "Kiwix title index")
        self.assertEqual(result["retrieval_status"], "source_text_ready")
        self.assertEqual(result["article_sources"][0]["title"], "Pottery")
        self.assertIn("made from clay", result["article_sources"][0]["text"])
        self.assertIn("content=wikipedia_en_all", opener.requests[2][0].full_url)
        self.assertIn("term=pottery", opener.requests[2][0].full_url)

    def test_empty_paged_catalog_retries_unbounded(self) -> None:
        opener = QueueOpener(
            FakeResponse(EMPTY_PAGED_CATALOG_XML, "http://127.0.0.1:8080/catalog/v2/entries?count=5", "application/atom+xml"),
            FakeResponse(CATALOG_XML, "http://127.0.0.1:8080/catalog/v2/entries?count=-1", "application/atom+xml"),
        )
        client = KiwixClient("http://127.0.0.1:8080", opener=opener)
        result = client.list_books(limit=5)
        self.assertEqual(result["books"][0]["name"], "wikipedia_en_all")
        self.assertIn("count=-1", opener.requests[1][0].full_url)

    def test_status_includes_sample_book_names_after_fallback(self) -> None:
        opener = QueueOpener(
            FakeResponse(EMPTY_PAGED_CATALOG_XML, "http://127.0.0.1:8080/catalog/v2/entries?count=5", "application/atom+xml"),
            FakeResponse(CATALOG_XML, "http://127.0.0.1:8080/catalog/v2/entries?count=-1", "application/atom+xml"),
        )
        client = KiwixClient("http://127.0.0.1:8080", opener=opener)
        result = client.status()
        self.assertEqual(result["matching_books"], 2)
        self.assertEqual(result["sample_books"][0]["name"], "wikipedia_en_all")

    def test_article_is_text_and_truncated(self) -> None:
        article = b"<html><body><h1>Title</h1><p>" + (b"x" * 1000) + b"</p></body></html>"
        opener = QueueOpener(FakeResponse(article, "http://127.0.0.1:8080/content/book/Page", "text/html; charset=utf-8"))
        client = KiwixClient("http://127.0.0.1:8080", opener=opener)
        result = client.get_article("/content/book/Page", max_chars=500)
        self.assertTrue(result["truncated"])
        self.assertIn("Title", result["text"])

    def test_article_rejects_other_origin(self) -> None:
        client = KiwixClient("http://127.0.0.1:8080", opener=QueueOpener())
        with self.assertRaises(KiwixError):
            client.get_article("http://example.com/content/book/Page")


class ProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = Mock()
        self.server = MCPServer(self.client)

    def test_legacy_initialize_and_tools(self) -> None:
        response = self.server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
        })
        self.assertEqual(response["result"]["protocolVersion"], "2025-03-26")
        tools = self.server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        self.assertEqual(len(tools["result"]["tools"]), 4)

    def test_modern_discovery(self) -> None:
        response = self.server.handle({
            "jsonrpc": "2.0", "id": "discover", "method": "server/discover",
            "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": MODERN_PROTOCOL_VERSION}},
        })
        self.assertEqual(response["result"]["supportedVersions"], [MODERN_PROTOCOL_VERSION])
        self.assertEqual(response["result"]["resultType"], "complete")

    def test_tool_errors_are_reported_to_model(self) -> None:
        self.client.status.side_effect = KiwixError("offline")
        response = self.server.handle({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "kiwix_status", "arguments": {}},
        })
        self.assertTrue(response["result"]["isError"])
        self.assertEqual(response["result"]["content"][0]["text"], "offline")


class ConfiguratorTests(unittest.TestCase):
    def test_merge_preserves_existing_server(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp.json"
            path.write_text(json.dumps({"mcpServers": {"other": {"url": "https://example.com/mcp"}}}))
            data = configure_lm_studio.load_config(path)
            data["mcpServers"]["kiwix"] = {"command": "/usr/bin/python3"}
            configure_lm_studio.write_config(path, data)
            written = json.loads(path.read_text())
            self.assertIn("other", written["mcpServers"])
            self.assertIn("kiwix", written["mcpServers"])
            self.assertEqual(len(list(Path(directory).glob("mcp.json.backup-*"))), 1)

    def test_server_entry_has_changeable_port(self) -> None:
        entry = configure_lm_studio.server_entry(
            Path("/tmp/kiwix_mcp.py"),
            python_path=Path("/usr/bin/python3"),
            host="127.0.0.1",
            port=9090,
            language="eng",
        )
        self.assertEqual(entry["env"]["KIWIX_PORT"], "9090")

    def test_configurator_rejects_invalid_base_url(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(configure_lm_studio.main(["--base-url", "file:///tmp/kiwix"]), 2)


if __name__ == "__main__":
    unittest.main()
