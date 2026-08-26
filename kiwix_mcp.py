#!/usr/bin/env python3
"""A dependency-free MCP bridge from LM Studio to a Kiwix HTTP server."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Any, Iterable


SERVER_NAME = "kiwix-mcp"
SERVER_VERSION = "1.1.0"
MODERN_PROTOCOL_VERSION = "2026-07-28"
LEGACY_PROTOCOL_VERSIONS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
MAX_HTTP_BYTES = 8 * 1024 * 1024
DEFAULT_ARTICLE_CHARS = 12_000
MAX_ARTICLE_CHARS = 50_000
SEARCH_SOURCE_COUNT = 2
SEARCH_SOURCE_CHARS = 8_000
TITLE_FALLBACK_BOOK_COUNT = 3


class KiwixError(RuntimeError):
    """A Kiwix connection, response, or validation error."""


def parse_port(value: str | int) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("port must be an integer") from exc
    if not 1 <= port <= 65_535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def parse_positive_float(value: str | float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("timeout must be a number") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("timeout must be greater than zero")
    return parsed


def _origin(url: str) -> tuple[str, str, int]:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise KiwixError("Kiwix URL must be an http:// or https:// URL with a host")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise KiwixError(f"Invalid port in Kiwix URL: {exc}") from exc
    return parsed.scheme.lower(), parsed.hostname.lower(), port


def normalize_base_url(value: str) -> str:
    value = value.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(value)
    _origin(value)
    if parsed.username or parsed.password:
        raise KiwixError("Kiwix URL must not contain credentials")
    if parsed.query or parsed.fragment:
        raise KiwixError("Kiwix URL must not contain a query string or fragment")
    return value


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(element: ET.Element, name: str) -> str:
    for child in element:
        if _local_name(child.tag) == name:
            return "".join(child.itertext()).strip()
    return ""


def _first_descendant_text(element: ET.Element, name: str) -> str:
    for child in element.iter():
        if _local_name(child.tag) == name:
            return "".join(child.itertext()).strip()
    return ""


class _TextExtractor(HTMLParser):
    _BLOCKS = {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }
    _SKIP = {"script", "style", "svg", "template", "noscript"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in self._SKIP:
            self.skip_stack.append(tag)
            return
        if not self.skip_stack and tag in self._BLOCKS:
            self.parts.append("\n")
        if not self.skip_stack and tag == "img":
            alt = dict(attrs).get("alt")
            if alt:
                self.parts.append(f" {alt} ")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self.skip_stack:
            if tag == self.skip_stack[-1]:
                self.skip_stack.pop()
            return
        if tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip_stack:
            self.parts.append(data)

    def text(self) -> str:
        value = "".join(self.parts).replace("\r", "")
        value = re.sub(r"[\t\f\v ]+", " ", value)
        value = re.sub(r" *\n *", "\n", value)
        value = re.sub(r"\n{2,}", "\n", value)
        return value.strip()


def html_to_text(value: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(value)
        parser.close()
        return parser.text()
    except Exception:
        # Kiwix archives can contain unusual legacy HTML. This fallback still
        # returns readable text without failing the entire tool call.
        return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", value))).strip()


def parse_catalog(xml_data: bytes | str) -> tuple[list[dict[str, Any]], int | None]:
    try:
        root = ET.fromstring(xml_data)
    except ET.ParseError as exc:
        raise KiwixError(f"Kiwix returned invalid catalog XML: {exc}") from exc

    books: list[dict[str, Any]] = []
    for entry in root.iter():
        if _local_name(entry.tag) != "entry":
            continue
        book: dict[str, Any] = {
            "id": _child_text(entry, "id").removeprefix("urn:uuid:"),
            "name": _child_text(entry, "name"),
            "title": _child_text(entry, "title"),
            "description": _child_text(entry, "summary"),
            "language": _child_text(entry, "language"),
            "category": _child_text(entry, "category"),
            "issued": _child_text(entry, "issued"),
        }
        article_count = _child_text(entry, "articleCount")
        if article_count.isdigit():
            book["article_count"] = int(article_count)
        content_url = ""
        for child in entry:
            if _local_name(child.tag) == "link" and child.attrib.get("type") == "text/html":
                content_url = child.attrib.get("href", "")
                break
        if content_url:
            book["content_url"] = content_url
        books.append({key: value for key, value in book.items() if value not in {"", None}})

    total_text = _first_descendant_text(root, "totalResults")
    total = int(total_text) if total_text.isdigit() else None
    return books, total


def parse_search_results(xml_data: bytes | str, base_url: str) -> dict[str, Any]:
    try:
        root = ET.fromstring(xml_data)
    except ET.ParseError as exc:
        raise KiwixError(f"Kiwix returned invalid search XML: {exc}") from exc

    items: list[dict[str, Any]] = []
    for element in root.iter():
        if _local_name(element.tag) != "item":
            continue
        link = _child_text(element, "link")
        if link:
            link = urllib.parse.urljoin(base_url + "/", link)
        book_title = ""
        for child in element:
            if _local_name(child.tag) == "book":
                book_title = _child_text(child, "title")
                break
        item: dict[str, Any] = {
            "title": _child_text(element, "title"),
            "url": link,
            "snippet": html_to_text(_child_text(element, "description")),
            "book": book_title,
        }
        word_count = _child_text(element, "wordCount")
        if word_count.isdigit():
            item["word_count"] = int(word_count)
        items.append({key: value for key, value in item.items() if value not in {"", None}})

    total_text = _first_descendant_text(root, "totalResults")
    start_text = _first_descendant_text(root, "startIndex")
    return {
        "total": int(total_text) if total_text.isdigit() else len(items),
        "start": int(start_text) if start_text.isdigit() else 0,
        "results": items,
    }


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_origin: tuple[str, str, int]) -> None:
        super().__init__()
        self.allowed_origin = allowed_origin

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        if _origin(newurl) != self.allowed_origin:
            raise KiwixError("Kiwix attempted to redirect to a different host; redirect blocked")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class KiwixClient:
    def __init__(
        self,
        base_url: str,
        *,
        default_language: str = "eng",
        timeout: float = 10.0,
        opener: Any | None = None,
    ) -> None:
        self.base_url = normalize_base_url(base_url)
        self.default_language = default_language.strip() or "eng"
        self.timeout = timeout
        self.origin = _origin(self.base_url)
        self.opener = opener or urllib.request.build_opener(_SameOriginRedirectHandler(self.origin))

    def _url(self, path: str, params: Iterable[tuple[str, Any]] = ()) -> str:
        url = self.base_url + "/" + path.lstrip("/")
        query = urllib.parse.urlencode(list(params), doseq=True)
        return f"{url}?{query}" if query else url

    def _fetch(self, url: str, *, accept: str) -> tuple[bytes, str, str]:
        if _origin(url) != self.origin:
            raise KiwixError("Refusing to contact a host other than the configured Kiwix server")
        request = urllib.request.Request(
            url,
            headers={"Accept": accept, "User-Agent": f"{SERVER_NAME}/{SERVER_VERSION}"},
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                data = response.read(MAX_HTTP_BYTES + 1)
                if len(data) > MAX_HTTP_BYTES:
                    raise KiwixError(f"Kiwix response exceeded {MAX_HTTP_BYTES // (1024 * 1024)} MiB")
                content_type = response.headers.get("Content-Type", "")
                final_url = response.geturl()
                if _origin(final_url) != self.origin:
                    raise KiwixError("Kiwix response came from an unexpected host")
                return data, content_type, final_url
        except KiwixError:
            raise
        except urllib.error.HTTPError as exc:
            raise KiwixError(f"Kiwix returned HTTP {exc.code} for {url}") from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            raise KiwixError(
                f"Cannot reach Kiwix at {self.base_url}: {reason}. "
                "Start the Kiwix local server and verify the configured port."
            ) from exc
        except OSError as exc:
            raise KiwixError(f"Cannot reach Kiwix at {self.base_url}: {exc}") from exc

    def status(self) -> dict[str, Any]:
        catalog = self.list_books(limit=5)
        books = catalog["books"]
        total = catalog.get("total")
        result: dict[str, Any] = {
            "connected": True,
            "base_url": self.base_url,
            "default_language": self.default_language,
        }
        if total is not None:
            result["matching_books"] = total
        if books:
            result["sample_books"] = [
                {
                    key: book[key]
                    for key in ("name", "title", "language")
                    if key in book
                }
                for book in books
            ]
        elif total:
            result["catalog_warning"] = (
                "Kiwix reported books but returned no catalog entries, even after the pagination fallback."
            )
        return result

    def list_books(
        self,
        *,
        query: str = "",
        language: str = "",
        limit: int = 20,
        start: int = 0,
    ) -> dict[str, Any]:
        if not 1 <= limit <= 50:
            raise KiwixError("limit must be between 1 and 50")
        if start < 0:
            raise KiwixError("start must be zero or greater")
        filters: list[tuple[str, Any]] = []
        if query.strip():
            filters.append(("q", query.strip()))
        if language.strip():
            filters.append(("lang", language.strip()))
        params: list[tuple[str, Any]] = [("count", limit), ("start", start), *filters]
        data, _, _ = self._fetch(
            self._url("/catalog/v2/entries", params),
            accept="application/atom+xml, application/xml;q=0.9",
        )
        books, total = parse_catalog(data)
        # Some Kiwix/libkiwix builds report totalResults correctly while
        # returning no entries for a positive count. That also leaves the
        # JavaScript welcome page showing a count with no book tiles. Retry
        # unbounded and paginate locally when that signature is observed.
        if not books and total is not None and start < total:
            fallback_params: list[tuple[str, Any]] = [("count", -1), ("start", 0), *filters]
            fallback_data, _, _ = self._fetch(
                self._url("/catalog/v2/entries", fallback_params),
                accept="application/atom+xml, application/xml;q=0.9",
            )
            all_books, fallback_total = parse_catalog(fallback_data)
            books = all_books[start : start + limit]
            if fallback_total is not None:
                total = fallback_total
        result: dict[str, Any] = {"start": start, "count": len(books), "books": books}
        if total is not None:
            result["total"] = total
        return result

    def search(
        self,
        query: str,
        *,
        book_names: list[str] | None = None,
        book_ids: list[str] | None = None,
        language: str = "",
        limit: int = 10,
        start: int = 0,
    ) -> dict[str, Any]:
        query = query.strip()
        if not query:
            raise KiwixError("query must not be empty")
        if not 1 <= limit <= 50:
            raise KiwixError("limit must be between 1 and 50")
        if start < 0:
            raise KiwixError("start must be zero or greater")
        params: list[tuple[str, Any]] = [
            ("pattern", query),
            ("pageLength", limit),
            ("start", start),
            ("format", "xml"),
        ]
        selected_ids = [book_id.strip() for book_id in (book_ids or []) if book_id.strip()]
        selected_names = [name.strip() for name in (book_names or []) if name.strip()]
        selected_books: list[dict[str, Any]] = []
        if selected_names:
            selected_books = self._find_books_by_names(selected_names)
            selected_ids.extend(str(book["id"]) for book in selected_books if book.get("id"))
        # Preserve order while preventing duplicate search selectors.
        selected_ids = list(dict.fromkeys(selected_ids))
        if selected_ids:
            params.extend(("books.id", book_id) for book_id in selected_ids)
        else:
            params.append(("books.filter.lang", language.strip() or self.default_language))

        search_error: KiwixError | None = None
        try:
            data, content_type, final_url = self._fetch(
                self._url("/search", params),
                accept="application/xml, application/rss+xml;q=0.9, text/html;q=0.5",
            )
        except KiwixError as exc:
            # A language filter can select more books than kiwix-serve's
            # multi-book search limit. Its title index is still usable, so a
            # 400 response gets one automatic exact-title recovery attempt.
            if start != 0 or "HTTP 400" not in str(exc):
                raise
            search_error = exc
            result: dict[str, Any] = {"total": 0, "start": 0, "results": []}
        else:
            if "/content/" in urllib.parse.urlsplit(final_url).path and "xml" not in content_type.lower():
                result = {
                    "total": 1,
                    "start": 0,
                    "results": [{"title": query, "url": final_url, "direct_match": True}],
                }
            else:
                result = parse_search_results(data, self.base_url)

        if start == 0 and not result.get("results"):
            fallback_books = self._fallback_books(
                selected_books=selected_books,
                selected_ids=selected_ids,
                language=language.strip() or self.default_language,
            )
            fallback_results = self._title_suggestion_results(query, fallback_books, limit=limit)
            if fallback_results:
                result = {
                    "total": len(fallback_results),
                    "start": 0,
                    "results": fallback_results,
                    "fallback_used": "Kiwix title index",
                }
                if search_error is not None:
                    result["full_text_warning"] = str(search_error)
            elif search_error is not None:
                raise search_error

        result["query"] = query
        return self._attach_article_sources(result)

    @staticmethod
    def _is_uuid(value: str) -> bool:
        return bool(
            re.fullmatch(
                r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
                value,
            )
        )

    def _find_books_by_names(self, names: list[str]) -> list[dict[str, Any]]:
        """Resolve logical catalog names and retain data needed by fallbacks.

        The OPDS ``name`` field is a logical book name, while the search API's
        ``books.name`` selector refers to a versioned ZIM content identifier.
        UUIDs avoid that ambiguity and remain stable across both APIs.
        """
        resolved: list[dict[str, Any]] = []
        for name in names:
            if self._is_uuid(name):
                books = self._find_books_by_ids([name])
                resolved.append(books[0] if books else {"id": name})
                continue
            data, _, _ = self._fetch(
                self._url("/catalog/v2/entries", (("count", -1), ("name", name))),
                accept="application/atom+xml, application/xml;q=0.9",
            )
            books, _ = parse_catalog(data)
            matches = [book for book in books if book.get("name") == name and book.get("id")]
            if not matches:
                raise KiwixError(
                    f"No Kiwix catalog book named {name!r}. "
                    "Use a name or id returned by kiwix_list_books."
                )
            # A logical name can have several dated editions. Prefer the most
            # recently issued one instead of searching duplicate versions.
            matches.sort(key=lambda book: str(book.get("issued", "")), reverse=True)
            resolved.append(matches[0])
        return resolved

    def _find_books_by_ids(self, book_ids: list[str]) -> list[dict[str, Any]]:
        books: list[dict[str, Any]] = []
        for book_id in dict.fromkeys(book_ids):
            try:
                data, _, _ = self._fetch(
                    self._url(f"/catalog/v2/entry/{urllib.parse.quote(book_id, safe='')}"),
                    accept="application/atom+xml, application/xml;q=0.9",
                )
                matches, _ = parse_catalog(data)
            except KiwixError:
                continue
            books.extend(book for book in matches if book.get("id") == book_id)
        return books

    def _fallback_books(
        self,
        *,
        selected_books: list[dict[str, Any]],
        selected_ids: list[str],
        language: str,
    ) -> list[dict[str, Any]]:
        books = list(selected_books)
        ids_with_content = {
            str(book.get("id")) for book in books if book.get("id") and book.get("content_url")
        }
        missing_ids = [book_id for book_id in selected_ids if book_id not in ids_with_content]
        if missing_ids:
            books.extend(self._find_books_by_ids(missing_ids))

        if not selected_ids:
            try:
                data, _, _ = self._fetch(
                    self._url("/catalog/v2/entries", (("count", -1), ("lang", language))),
                    accept="application/atom+xml, application/xml;q=0.9",
                )
                books, _ = parse_catalog(data)
            except KiwixError:
                books = []
            # An encyclopedia is the most useful title-index fallback for a
            # general factual query. Larger and newer archives win ties.
            books.sort(
                key=lambda book: (
                    str(book.get("category", "")).lower() == "wikipedia",
                    int(book.get("article_count", 0)),
                    str(book.get("issued", "")),
                ),
                reverse=True,
            )

        unique: list[dict[str, Any]] = []
        seen: set[str] = set()
        for book in books:
            key = str(book.get("id") or book.get("content_url") or "")
            if not key or key in seen or not book.get("content_url"):
                continue
            seen.add(key)
            unique.append(book)
            if len(unique) >= TITLE_FALLBACK_BOOK_COUNT:
                break
        return unique

    def _title_suggestion_results(
        self,
        query: str,
        books: list[dict[str, Any]],
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for book in books:
            try:
                content_base = self._article_url(str(book["content_url"]).rstrip("/"))
            except (KeyError, KiwixError):
                continue
            content_name = urllib.parse.unquote(
                urllib.parse.urlsplit(content_base).path.rstrip("/").rsplit("/", 1)[-1]
            )
            try:
                data, _, _ = self._fetch(
                    self._url(
                        "/suggest",
                        (("content", content_name), ("term", query), ("count", limit), ("start", 0)),
                    ),
                    accept="application/json",
                )
                payload = json.loads(data.decode("utf-8-sig"))
            except (KiwixError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            suggestions = payload.get("suggestions", []) if isinstance(payload, dict) else payload
            if not isinstance(suggestions, list):
                continue
            for suggestion in suggestions:
                if not isinstance(suggestion, dict) or suggestion.get("kind") != "path":
                    continue
                raw_path = html.unescape(str(suggestion.get("path", ""))).strip()
                if not raw_path:
                    continue
                try:
                    if urllib.parse.urlsplit(raw_path).scheme or raw_path.startswith(("/content/", "/raw/")):
                        article_url = self._article_url(raw_path)
                    else:
                        encoded_path = urllib.parse.quote(
                            raw_path.lstrip("/"),
                            safe="/:@!$&'()*+,;=-._~",
                        )
                        article_url = self._article_url(content_base + "/" + encoded_path)
                except KiwixError:
                    continue
                if article_url in seen_urls:
                    continue
                seen_urls.add(article_url)
                title = html_to_text(str(suggestion.get("label") or suggestion.get("value") or query))
                result: dict[str, Any] = {
                    "title": title or query,
                    "url": article_url,
                    "title_index_match": True,
                }
                if book.get("title"):
                    result["book"] = book["title"]
                results.append(result)
                if len(results) >= limit:
                    return results
        return results

    def _attach_article_sources(self, result: dict[str, Any]) -> dict[str, Any]:
        sources: list[dict[str, Any]] = []
        source_errors: list[dict[str, str]] = []
        seen_urls: set[str] = set()
        candidates = result.get("results", [])
        if not isinstance(candidates, list):
            candidates = []
        for candidate in candidates[: SEARCH_SOURCE_COUNT * 3]:
            if len(sources) >= SEARCH_SOURCE_COUNT:
                break
            if not isinstance(candidate, dict):
                continue
            url = str(candidate.get("url", "")).strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            try:
                article = self.get_article(url, max_chars=SEARCH_SOURCE_CHARS)
            except KiwixError as exc:
                source_errors.append({"url": url, "error": str(exc)})
                continue
            text = str(article.get("text", "")).strip()
            if not text:
                source_errors.append({"url": url, "error": "Kiwix returned an empty article"})
                continue
            source: dict[str, Any] = {
                "title": str(candidate.get("title") or result.get("query") or "Kiwix article"),
                "url": article["url"],
                "text": text,
                "truncated": bool(article.get("truncated")),
            }
            if candidate.get("book"):
                source["book"] = candidate["book"]
            sources.append(source)

        if sources:
            status = "source_text_ready"
            instruction = (
                "Answer using article_sources[].text and cite article_sources[].url. "
                "Kiwix successfully supplied offline source text: do not claim that no article was found, "
                "and do not replace it with unstated general knowledge."
            )
        elif candidates:
            status = "matches_found_but_text_unavailable"
            instruction = (
                "Search matches exist, but no readable article text was retrieved. State that source reading "
                "failed and include the result URLs; do not invent an answer from general knowledge."
            )
        else:
            status = "no_offline_match"
            instruction = (
                "No offline Kiwix source matched this query. Say that plainly; do not silently answer from "
                "general knowledge or recommend the internet unless the user asks."
            )

        output: dict[str, Any] = {
            "answering_instruction": instruction,
            "retrieval_status": status,
            "query": result.get("query", ""),
            "article_sources": sources,
        }
        output.update({key: value for key, value in result.items() if key != "query"})
        if source_errors:
            output["source_errors"] = source_errors
        return output

    def _article_url(self, reference: str) -> str:
        reference = reference.strip()
        if not reference:
            raise KiwixError("url must not be empty")
        parsed_reference = urllib.parse.urlsplit(reference)
        base_path = urllib.parse.urlsplit(self.base_url).path.rstrip("/")
        if parsed_reference.scheme:
            url = reference
        else:
            if base_path and (reference.startswith("/content/") or reference.startswith("/raw/")):
                reference = base_path + reference
            url = urllib.parse.urljoin(self.base_url + "/", reference)
        if _origin(url) != self.origin:
            raise KiwixError("Article URL must belong to the configured Kiwix server")
        path = urllib.parse.unquote(urllib.parse.urlsplit(url).path)
        allowed_prefixes = (base_path + "/content/", base_path + "/raw/")
        if not any(path.startswith(prefix) for prefix in allowed_prefixes):
            raise KiwixError("Article URL must point to a Kiwix /content/ or /raw/ path")
        return url

    def get_article(self, reference: str, *, max_chars: int = DEFAULT_ARTICLE_CHARS) -> dict[str, Any]:
        if not 500 <= max_chars <= MAX_ARTICLE_CHARS:
            raise KiwixError(f"max_chars must be between 500 and {MAX_ARTICLE_CHARS}")
        url = self._article_url(reference)
        data, content_type, final_url = self._fetch(
            url,
            accept="text/html, text/plain;q=0.9, application/xhtml+xml;q=0.8",
        )
        charset_match = re.search(r"charset=([^;\s]+)", content_type, flags=re.IGNORECASE)
        charset = charset_match.group(1).strip('"\'') if charset_match else "utf-8"
        try:
            decoded = data.decode(charset, errors="replace")
        except LookupError:
            decoded = data.decode("utf-8", errors="replace")
        if "html" in content_type.lower() or "<html" in decoded[:1000].lower():
            text = html_to_text(decoded)
        else:
            text = decoded.strip()
        truncated = len(text) > max_chars
        if truncated:
            text = text[:max_chars].rstrip() + "\n\n[Article truncated]"
        return {
            "url": final_url,
            "content_type": content_type.split(";", 1)[0] or "unknown",
            "truncated": truncated,
            "text": text,
        }


READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

SERVER_INSTRUCTIONS = (
    "Use kiwix_search for factual questions about the offline library. It performs search and article "
    "reading in one call. When retrieval_status is source_text_ready, answer from article_sources[].text, "
    "cite article_sources[].url, and never claim that Kiwix found no article. Do not silently substitute "
    "general knowledge when retrieval_status is anything else. All tools are read-only."
)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "kiwix_status",
        "title": "Check Kiwix connection",
        "description": "Check whether the configured local Kiwix server is reachable and report its endpoint.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "kiwix_list_books",
        "title": "List Kiwix books",
        "description": "List or filter the ZIM books available from the local Kiwix library. Use a result's id (preferred) or name with kiwix_search when a specific book should be searched.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional text found in a book title or description."},
                "language": {"type": "string", "description": "Optional ISO 639-3 language code, such as eng."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                "start": {"type": "integer", "minimum": 0, "default": 0},
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "kiwix_search",
        "title": "Search and read Kiwix",
        "description": "Use this for questions about the offline library. In one call it searches Kiwix, falls back to exact title lookup when needed, and returns readable article text in article_sources. Answer from that text and cite its URL. Select books with book_ids (preferred) or logical book_names; if omitted, the configured language is searched.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "description": "Search terms."},
                "book_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional logical names from kiwix_list_books. The bridge resolves these to book UUIDs.",
                },
                "book_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional book UUIDs from kiwix_list_books. Preferred over names because IDs are unambiguous.",
                },
                "language": {"type": "string", "description": "ISO 639-3 language code used when no book names or IDs are supplied."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
                "start": {"type": "integer", "minimum": 0, "default": 0},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "kiwix_get_article",
        "title": "Read Kiwix article",
        "description": "Fetch readable text from a specific Kiwix URL. Normally unnecessary because kiwix_search now reads the best results automatically. Only content on the configured Kiwix server is allowed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "minLength": 1, "description": "A /content/ or /raw/ URL returned by kiwix_search."},
                "max_chars": {
                    "type": "integer",
                    "minimum": 500,
                    "maximum": MAX_ARTICLE_CHARS,
                    "default": DEFAULT_ARTICLE_CHARS,
                    "description": "Maximum article characters returned to the model.",
                },
            },
            "required": ["url"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
]


def _json_tool_result(value: dict[str, Any], *, modern: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {
        "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False, indent=2)}],
        "structuredContent": value,
        "isError": False,
    }
    if modern:
        result["resultType"] = "complete"
        result["_meta"] = {
            "io.modelcontextprotocol/serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}
        }
    return result


def _tool_error(message: str, *, modern: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {
        "content": [{"type": "text", "text": message}],
        "isError": True,
    }
    if modern:
        result["resultType"] = "complete"
        result["_meta"] = {
            "io.modelcontextprotocol/serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}
        }
    return result


class MCPServer:
    def __init__(self, client: KiwixClient) -> None:
        self.client = client

    @staticmethod
    def _is_modern(params: Any) -> bool:
        if not isinstance(params, dict):
            return False
        meta = params.get("_meta", {})
        return isinstance(meta, dict) and meta.get("io.modelcontextprotocol/protocolVersion") == MODERN_PROTOCOL_VERSION

    @staticmethod
    def _response(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    @staticmethod
    def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

    def call_tool(self, name: str, arguments: dict[str, Any], *, modern: bool = False) -> dict[str, Any]:
        try:
            if name == "kiwix_status":
                value = self.client.status()
            elif name == "kiwix_list_books":
                value = self.client.list_books(
                    query=str(arguments.get("query", "")),
                    language=str(arguments.get("language", "")),
                    limit=int(arguments.get("limit", 20)),
                    start=int(arguments.get("start", 0)),
                )
            elif name == "kiwix_search":
                raw_names = arguments.get("book_names", [])
                if not isinstance(raw_names, list) or not all(isinstance(item, str) for item in raw_names):
                    raise KiwixError("book_names must be an array of strings")
                raw_ids = arguments.get("book_ids", [])
                if not isinstance(raw_ids, list) or not all(isinstance(item, str) for item in raw_ids):
                    raise KiwixError("book_ids must be an array of strings")
                value = self.client.search(
                    str(arguments.get("query", "")),
                    book_names=raw_names,
                    book_ids=raw_ids,
                    language=str(arguments.get("language", "")),
                    limit=int(arguments.get("limit", 10)),
                    start=int(arguments.get("start", 0)),
                )
            elif name == "kiwix_get_article":
                value = self.client.get_article(
                    str(arguments.get("url", "")),
                    max_chars=int(arguments.get("max_chars", DEFAULT_ARTICLE_CHARS)),
                )
            else:
                return _tool_error(f"Unknown tool: {name}", modern=modern)
            return _json_tool_result(value, modern=modern)
        except (KiwixError, TypeError, ValueError) as exc:
            return _tool_error(str(exc), modern=modern)

    def handle(self, request: Any) -> dict[str, Any] | None:
        if not isinstance(request, dict):
            return self._error(None, -32600, "Invalid Request")
        request_id = request.get("id")
        method = request.get("method")
        params = request.get("params", {})

        if request_id is None:
            # Client notifications do not receive JSON-RPC responses.
            return None
        if not isinstance(method, str):
            return self._error(request_id, -32600, "Invalid Request")
        if not isinstance(params, dict):
            return self._error(request_id, -32602, "Invalid params")

        modern = self._is_modern(params)
        if method == "server/discover":
            return self._response(
                request_id,
                {
                    "resultType": "complete",
                    "supportedVersions": [MODERN_PROTOCOL_VERSION],
                    "capabilities": {"tools": {}},
                    "instructions": SERVER_INSTRUCTIONS,
                    "ttlMs": 3_600_000,
                    "cacheScope": "public",
                    "_meta": {
                        "io.modelcontextprotocol/serverInfo": {
                            "name": SERVER_NAME,
                            "version": SERVER_VERSION,
                        }
                    },
                },
            )
        if method == "initialize":
            requested = str(params.get("protocolVersion", ""))
            selected = requested if requested in LEGACY_PROTOCOL_VERSIONS else LEGACY_PROTOCOL_VERSIONS[0]
            return self._response(
                request_id,
                {
                    "protocolVersion": selected,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": SERVER_INSTRUCTIONS,
                },
            )
        if method == "ping":
            return self._response(request_id, {})
        if method == "tools/list":
            result: dict[str, Any] = {"tools": TOOLS}
            if modern:
                result.update(
                    {
                        "resultType": "complete",
                        "ttlMs": 3_600_000,
                        "cacheScope": "public",
                        "_meta": {
                            "io.modelcontextprotocol/serverInfo": {
                                "name": SERVER_NAME,
                                "version": SERVER_VERSION,
                            }
                        },
                    }
                )
            return self._response(request_id, result)
        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments", {})
            if not isinstance(name, str) or not isinstance(arguments, dict):
                return self._error(request_id, -32602, "tools/call requires a tool name and object arguments")
            return self._response(request_id, self.call_tool(name, arguments, modern=modern))
        return self._error(request_id, -32601, f"Method not found: {method}")

    def serve(self) -> None:
        for raw_line in sys.stdin.buffer:
            if not raw_line.strip():
                continue
            try:
                message = json.loads(raw_line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                response = self._error(None, -32700, "Parse error")
            else:
                try:
                    response = self.handle(message)
                except Exception as exc:  # Keep the protocol process alive on unexpected errors.
                    print(f"Unexpected MCP server error: {exc}", file=sys.stderr, flush=True)
                    request_id = message.get("id") if isinstance(message, dict) else None
                    response = self._error(request_id, -32603, "Internal error")
            if response is not None:
                encoded = json.dumps(response, ensure_ascii=False, separators=(",", ":"))
                sys.stdout.write(encoded + "\n")
                sys.stdout.flush()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=os.environ.get("KIWIX_BASE_URL"), help="Full Kiwix root URL; overrides host and port.")
    parser.add_argument("--scheme", choices=("http", "https"), default=os.environ.get("KIWIX_SCHEME", "http"))
    parser.add_argument("--host", default=os.environ.get("KIWIX_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=parse_port, default=os.environ.get("KIWIX_PORT", "8080"))
    parser.add_argument("--default-language", default=os.environ.get("KIWIX_DEFAULT_LANGUAGE", "eng"))
    parser.add_argument("--timeout", type=parse_positive_float, default=os.environ.get("KIWIX_TIMEOUT", "10"))
    parser.add_argument("--check", action="store_true", help="Check Kiwix connectivity, print JSON, and exit.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {SERVER_VERSION}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    base_url = args.base_url or f"{args.scheme}://{args.host}:{args.port}"
    try:
        client = KiwixClient(
            base_url,
            default_language=args.default_language,
            timeout=args.timeout,
        )
    except KiwixError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    if args.check:
        try:
            print(json.dumps(client.status(), ensure_ascii=False, indent=2))
            return 0
        except KiwixError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    MCPServer(client).serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
