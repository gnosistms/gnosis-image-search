"""Image-source adapters owned by the interactive search app."""

from __future__ import annotations

from search_runtime import (check_work, network_timeout, pause, count, note_failure, WorkExpired, submit, map_work)

import csv
import concurrent.futures
from contextlib import closing, contextmanager
import hashlib
import html
from html.parser import HTMLParser
from http.client import HTTPConnection
import io
import json
import os
import re
import select
import sqlite3
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import zipfile
from itertools import islice
from pathlib import Path

try:
    from rapidfuzz import fuzz
except ImportError:  # pragma: no cover - packaged builds include RapidFuzz
    fuzz = None
    import difflib


NGA_ARCHIVE_URL = (
    "https://codeload.github.com/NationalGalleryOfArt/"
    "opendata/zip/refs/heads/main"
)
NGA_REFRESH_SECONDS = 7 * 24 * 60 * 60
NGA_OBJECTS_SUFFIX = "/data/objects.csv"
NGA_IMAGES_SUFFIX = "/data/published_images.csv"
NGA_COMPOUND_CONCEPTS = {
    # "Rose Cross" is the historical Rosicrucian concept, not an invitation
    # to combine every catalog use of the color rose with every crossed shape.
    ("rose", "cross"): ("rosicrucian",),
}
_LOC_IMAGE_SIZE = re.compile(r"#h=(\d+)&w=(\d+)$")
_RASTER_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")
_HTML_TAG = re.compile(r"<[^>]+>")
_COMMONS_SEARCH_STOPWORDS = frozenset((
    "a", "an", "and", "at", "by", "for", "from", "in", "into", "of",
    "on", "the", "to", "with", "image", "images", "photo", "photograph",
    "picture", "art", "artwork", "painting", "object", "work",
))
_COMMONS_METADATA_FIELDS = (
    "ObjectName", "ImageDescription", "Description", "Categories",
    "DepictedPeople", "DepictedPlace", "Credit", "Artist",
)
_COMMONS_PRIMARY_METADATA_FIELDS = (
    "ObjectName", "ImageDescription", "Description",
    "DepictedPeople", "DepictedPlace", "Artist",
)
GETTY_SEARCH_URL = "https://www.getty.edu/art/collection/api/search"
GETTY_COLLECTION_URL = "https://www.getty.edu/art/collection"
GETTY_IIIF_IMAGE_URL = "https://media.getty.edu/iiif/image"
GETTY_CC0_LICENSES = frozenset((
    "http://creativecommons.org/publicdomain/zero/1.0",
    "https://creativecommons.org/publicdomain/zero/1.0",
))
YALE_SEARCH_URL = "https://lux.collections.yale.edu/api/search/item"
YALE_MUSEUM_NAMES = (
    "Yale University Art Gallery",
    "Yale Center for British Art",
)
YALE_MANIFEST_URL = "https://manifests.collections.yale.edu/{museum}/obj/{object_id}"
YALE_IMAGE_BASE = "https://images.collections.yale.edu/"
YALE_WIKIDATA_MUSEUMS = {"P8583": "yuag", "P9789": "ycba"}
YALE_OBJECT_URLS = {
    "yuag": "https://artgallery.yale.edu/collections/objects/{}",
    "ycba": "https://collections.britishart.yale.edu/catalog/tms:{}",
}
YALE_DATA_HEADERS = {
    "User-Agent": "Gnosis Image Search (https://github.com/gnosistms/gnosis-image-search, sirhans@gmail.com)",
}
WIKIDATA_API_URL = "https://www.wikidata.org/w/api.php"
_COMMONS_INSTITUTIONS = {
    "aic": ("Institution:Art Institute of Chicago",),
    "yale": tuple("Institution:" + name for name in YALE_MUSEUM_NAMES),
}
PARIS_MUSEES_GRAPHQL_URL = (
    "https://apicollections.parismusees.paris.fr/graphql"
)
MIA_SEARCH_URL = "https://search.artsmia.org"
MIA_IMAGE_CDN_URL = "https://img.artsmia.org/web_objects_cache"
UNIVERSAL_COMASONRY_BASE_URL = "https://www.universalfreemasonry.org"
UNIVERSAL_COMASONRY_GALLERIES_URL = (
    UNIVERSAL_COMASONRY_BASE_URL + "/en/masonic-galleries"
)
MANDRAGORE_BASE_URL = "https://mandragore.bnf.fr"
MANDRAGORE_PAGE_SIZE = 50
MANDRAGORE_MAX_PAGES = 8
MANDRAGORE_MAX_KEYWORDS = 4
MANDRAGORE_LICENSE = (
    "BnF/Gallica: free non-commercial reuse with credit; "
    "commercial reuse requires a BnF licence"
)
UNIVERSAL_COMASONRY_CATALOG_TTL = 7 * 24 * 60 * 60
_UNIVERSAL_COMASONRY_CATALOG_LOCK = threading.Lock()
_UNIVERSAL_COMASONRY_REFRESH_LOCK = threading.Lock()
_UNIVERSAL_COMASONRY_REFRESH_THREAD: threading.Thread | None = None


def _nga_artwork_url(object_id: str, title: str) -> str:
    """Build the NGA's current ID-and-title artwork route."""
    normalized = unicodedata.normalize("NFKD", str(title or ""))
    ascii_title = normalized.encode("ascii", "ignore").decode("ascii").casefold()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_title).strip("-")
    suffix = f"-{slug}" if slug else ""
    return f"https://www.nga.gov/artworks/{object_id}{suffix}"


class _UniversalComasonryGalleryParser(HTMLParser):
    """Extract gallery links and their images from Universal Co-Masonry HTML."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.current_href = ""
        self.records: list[dict] = []

    def handle_starttag(self, tag: str, attrs):
        values = {str(name).lower(): str(value or "") for name, value in attrs}
        if tag.lower() == "a":
            href = values.get("href", "").replace("\\", "/")
            self.current_href = href if href.startswith("/en/gallery/") else ""
            return
        if tag.lower() != "img" or not self.current_href:
            return
        source = values.get("src", "").replace("\\", "/")
        if "/gallery_images/" not in source.lower():
            return
        self.records.append({
            "page_path": self.current_href,
            "image_path": source,
            "title": html.unescape(values.get("alt", "")).strip(),
        })

    def handle_endtag(self, tag: str):
        if tag.lower() == "a":
            self.current_href = ""


class _UniversalComasonryDetailParser(HTMLParser):
    """Extract the image-specific description without indexing page chrome."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_description = False
        self.description_span_depth = 0
        self.description: list[str] = []

    def handle_starttag(self, tag: str, attrs):
        values = {str(name).lower(): str(value or "") for name, value in attrs}
        if (
            tag.lower() == "span"
            and values.get("id", "").casefold() == "galleryimagedescription"
        ):
            self.in_description = True
            self.description_span_depth = 1
        elif self.in_description and tag.lower() == "span":
            self.description_span_depth += 1

    def handle_data(self, data: str):
        if self.in_description:
            self.description.append(data)

    def handle_endtag(self, tag: str):
        if self.in_description and tag.lower() == "span":
            self.description_span_depth -= 1
            if self.description_span_depth <= 0:
                self.in_description = False


class _UniversalComasonryIndexParser(HTMLParser):
    """Extract the 36 gallery overview links and their human-readable names."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.current_href = ""
        self.current_title: list[str] = []
        self.in_heading = False
        self.galleries: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs):
        values = {str(name).lower(): str(value or "") for name, value in attrs}
        if tag.lower() == "a":
            href = values.get("href", "").replace("\\", "/").rstrip("/")
            parts = [part for part in href.split("/") if part]
            self.current_href = href if parts[:2] == ["en", "gallery"] and len(parts) == 3 else ""
            self.current_title = []
        elif tag.lower() == "h6" and self.current_href:
            self.in_heading = True

    def handle_data(self, data: str):
        if self.in_heading:
            self.current_title.append(data)

    def handle_endtag(self, tag: str):
        if tag.lower() == "h6":
            self.in_heading = False
        elif tag.lower() == "a":
            if self.current_href:
                title = " ".join("".join(self.current_title).split())
                if title:
                    self.galleries.append((self.current_href, title))
            self.current_href = ""
            self.current_title = []
            self.in_heading = False


class _JsonLdParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_json_ld = False
        self.current: list[str] = []
        self.payloads: list[str] = []

    def handle_starttag(self, tag: str, attrs):
        values = {str(name).lower(): str(value or "") for name, value in attrs}
        if tag.lower() == "script" and "ld+json" in values.get("type", "").lower():
            self.in_json_ld = True
            self.current = []

    def handle_data(self, data: str):
        if self.in_json_ld:
            self.current.append(data)

    def handle_endtag(self, tag: str):
        if tag.lower() == "script" and self.in_json_ld:
            self.payloads.append("".join(self.current))
            self.in_json_ld = False
            self.current = []


class _ParisMuseesDescriptionParser(HTMLParser):
    TARGETS = frozenset((
        "field-name-field-oeuvre-description-icono",
        "field-name-field-commentaire-historique",
    ))

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.current = ""
        self.depth = 0
        self.sections: dict[str, list[str]] = {}

    def handle_starttag(self, tag: str, attrs):
        if tag.lower() != "div":
            return
        values = {str(name).lower(): str(value or "") for name, value in attrs}
        classes = set(values.get("class", "").split())
        target = next((name for name in self.TARGETS if name in classes), "")
        if not self.current and target:
            self.current = target
            self.depth = 1
            self.sections.setdefault(target, [])
        elif self.current:
            self.depth += 1

    def handle_data(self, data: str):
        if self.current:
            self.sections[self.current].append(data)

    def handle_endtag(self, tag: str):
        if tag.lower() == "div" and self.current:
            self.depth -= 1
            if self.depth <= 0:
                self.current = ""


def parse_universal_comasonry_gallery_index(document: str) -> list[tuple[str, str]]:
    parser = _UniversalComasonryIndexParser()
    parser.feed(document or "")
    return list(dict.fromkeys(parser.galleries))


def parse_universal_comasonry_gallery_page(
    document: str, gallery_title: str = ""
) -> list[dict]:
    """Convert one native gallery page into shared image result records."""
    parser = _UniversalComasonryGalleryParser()
    parser.feed(document or "")
    results = []
    seen = set()
    for record in parser.records:
        image_url = urllib.parse.urljoin(
            UNIVERSAL_COMASONRY_BASE_URL + "/", record["image_path"]
        )
        page_url = urllib.parse.urljoin(
            UNIVERSAL_COMASONRY_BASE_URL + "/", record["page_path"]
        )
        source_id = Path(urllib.parse.urlparse(image_url).path).stem
        if not source_id or source_id in seen:
            continue
        seen.add(source_id)
        results.append({
            "source": "universal_comasonry", "source_id": source_id,
            "title": record["title"] or "Untitled",
            "artist": "", "date": "", "medium": gallery_title,
            "license": "Check Universal Co-Masonry copyright and reuse terms",
            "page_url": page_url, "image_url": image_url,
            "thumb_url": image_url, "width": 0, "height": 0,
            "requires_source_visit": True,
        })
    return results


def parse_universal_comasonry_detail_page(document: str) -> str:
    """Return the searchable description attached to one gallery image."""
    parser = _UniversalComasonryDetailParser()
    parser.feed(document or "")
    return " ".join("".join(parser.description).split())


def parse_getty_detail_page(document: str) -> str:
    """Extract Getty's structured artwork essay from its public object page."""
    parser = _JsonLdParser()
    parser.feed(document)
    descriptions = []
    for payload in parser.payloads:
        try:
            data = json.loads(payload)
        except (TypeError, ValueError):
            continue
        for node in _walk_dicts(data):
            description = _clean_description(node.get("description"))
            if description:
                descriptions.append(description)
    return max(descriptions, key=len, default="")


def parse_paris_musees_detail_page(document: str) -> str:
    """Extract iconographic and historical descriptions from an object page."""
    parser = _ParisMuseesDescriptionParser()
    parser.feed(document)
    sections = []
    for name in (
        "field-name-field-oeuvre-description-icono",
        "field-name-field-commentaire-historique",
    ):
        text = " ".join("".join(parser.sections.get(name, [])).split())
        text = re.sub(
            r"^(?:Description iconographique|Commentaire historique)\s*:\s*",
            "", text, flags=re.IGNORECASE,
        )
        if text:
            sections.append(text)
    return "\n\n".join(sections)


def _universal_comasonry_fetch_text(url: str, timeout: int = 20) -> str:
    request = urllib.request.Request(url, headers={
        "User-Agent": "GnosisImages/1.0 (personal research image search)",
        "Accept": "text/html,application/xhtml+xml",
    })
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", "replace")


def _universal_comasonry_catalog_path() -> Path:
    import sources
    return Path(sources.CACHE) / "universal_comasonry_catalog.json"


def _read_universal_comasonry_catalog(
    path: Path, *, allow_stale: bool = False
) -> list[dict] | None:
    try:
        if (
            not allow_stale
            and time.time() - path.stat().st_mtime > UNIVERSAL_COMASONRY_CATALOG_TTL
        ):
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, list):
            return None
        if any(not isinstance(item, dict) for item in payload):
            return None
        return payload
    except (OSError, ValueError, TypeError):
        return None


def _universal_comasonry_catalog_needs_refresh(
    path: Path, records: list[dict]
) -> tuple[bool, bool]:
    """Return (needs_refresh, rebuild_index) for a usable disk catalog."""
    try:
        stale = time.time() - path.stat().st_mtime > UNIVERSAL_COMASONRY_CATALOG_TTL
    except OSError:
        stale = True
    # Older caches could contain an empty ``search_text`` after a failed or
    # deferred crawl, which looked complete forever.  The explicit marker
    # distinguishes an attempted detail-page extraction from legacy records.
    missing_descriptions = any(not item.get("detail_enriched") for item in records)
    return stale or missing_descriptions, stale


def _write_universal_comasonry_catalog(path: Path, records: list[dict]) -> None:
    if not records:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(records, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        temporary.replace(path)
    except OSError:
        pass


def _build_universal_comasonry_catalog(*, enrich: bool = True) -> list[dict]:
    index = _universal_comasonry_fetch_text(UNIVERSAL_COMASONRY_GALLERIES_URL)
    galleries = parse_universal_comasonry_gallery_index(index)

    def fetch_gallery(gallery: tuple[str, str]) -> list[dict]:
        path, title = gallery
        document = _universal_comasonry_fetch_text(
            urllib.parse.urljoin(UNIVERSAL_COMASONRY_BASE_URL + "/", path)
        )
        return parse_universal_comasonry_gallery_page(document, title)

    records = []
    # The source has no search API. Fetch its small set of overview pages in
    # parallel once, then reuse the disk catalog for a week.
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        futures = [submit(executor, fetch_gallery, gallery) for gallery in galleries]
        for future in concurrent.futures.as_completed(futures):
            try:
                records.extend(future.result())
            except Exception:
                continue

    records.sort(key=lambda item: (item["medium"].casefold(), item["title"].casefold()))
    return _enrich_universal_comasonry_catalog(records) if enrich else records


def _enrich_universal_comasonry_item(item: dict) -> dict:
    enriched = dict(item)
    try:
        document = _universal_comasonry_fetch_text(item["page_url"])
        description = parse_universal_comasonry_detail_page(document)
        enriched["search_text"] = description
        enriched["description"] = description
    except Exception:
        enriched["search_text"] = ""
        enriched["description"] = ""
    enriched["detail_enriched"] = True
    return enriched


def _enrich_universal_comasonry_catalog(records: list[dict]) -> list[dict]:

    # Descriptive captions live only on the individual image pages. Fetch them
    # once while building the weekly cache so subject/name searches can find
    # images whose thumbnail titles use different terminology.
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        records = list(map_work(executor, _enrich_universal_comasonry_item, records))
    records.sort(key=lambda item: (item["medium"].casefold(), item["title"].casefold()))
    return records


def _refresh_universal_comasonry_catalog(
    path: Path, records: list[dict], rebuild_index: bool
) -> None:
    global _UNIVERSAL_COMASONRY_REFRESH_THREAD
    try:
        with _UNIVERSAL_COMASONRY_CATALOG_LOCK:
            if rebuild_index:
                records = _build_universal_comasonry_catalog(enrich=False)
            records = _enrich_universal_comasonry_catalog(records)
            _write_universal_comasonry_catalog(path, records)
    except Exception:
        # The existing catalog remains usable when an offline refresh fails.
        pass
    finally:
        with _UNIVERSAL_COMASONRY_REFRESH_LOCK:
            _UNIVERSAL_COMASONRY_REFRESH_THREAD = None


def _schedule_universal_comasonry_refresh(
    path: Path, records: list[dict], *, rebuild_index: bool
) -> None:
    """Refresh a usable catalog in the background without delaying search."""
    global _UNIVERSAL_COMASONRY_REFRESH_THREAD
    with _UNIVERSAL_COMASONRY_REFRESH_LOCK:
        if (
            _UNIVERSAL_COMASONRY_REFRESH_THREAD is not None
            and _UNIVERSAL_COMASONRY_REFRESH_THREAD.is_alive()
        ):
            return
        thread = threading.Thread(
            target=_refresh_universal_comasonry_catalog,
            args=(path, [dict(item) for item in records], rebuild_index),
            name="universal-comasonry-catalog-refresh",
            daemon=True,
        )
        _UNIVERSAL_COMASONRY_REFRESH_THREAD = thread
        thread.start()


def _load_universal_comasonry_catalog() -> list[dict]:
    path = _universal_comasonry_catalog_path()
    cached = _read_universal_comasonry_catalog(path, allow_stale=True)
    if cached is not None:
        needs_refresh, rebuild_index = _universal_comasonry_catalog_needs_refresh(
            path, cached
        )
        if needs_refresh:
            _schedule_universal_comasonry_refresh(
                path, cached, rebuild_index=rebuild_index
            )
        return cached
    with _UNIVERSAL_COMASONRY_CATALOG_LOCK:
        cached = _read_universal_comasonry_catalog(path, allow_stale=True)
        if cached is not None:
            return cached
        # A brand-new installation only needs the 36 overview pages before it
        # can search. The much larger detail-page crawl is completed in the
        # background and atomically replaces this immediately usable catalog.
        records = _build_universal_comasonry_catalog(enrich=False)
        _write_universal_comasonry_catalog(path, records)
    _schedule_universal_comasonry_refresh(path, records, rebuild_index=False)
    return records


def _universal_comasonry_match_score(query: str, item: dict) -> tuple[float, str]:
    query_words = list(dict.fromkeys(_commons_search_tokens(query)))
    metadata_text = " ".join((
        str(item.get("title") or ""), str(item.get("medium") or ""),
        str(item.get("page_url") or "").replace("-", " "),
        str(item.get("search_text") or item.get("description") or ""),
    ))
    metadata_words = list(dict.fromkeys(_commons_search_tokens(metadata_text)))
    if not query_words or not metadata_words:
        return 0.0, str(item.get("title") or "").casefold()
    matched = sum(
        any(_commons_word_matches(query_word, word) for word in metadata_words)
        for query_word in query_words
    )
    # Require coherent concept coverage, rather than admitting any substring.
    # In particular, "tree" must not match "streets" and a generic "of"
    # must not help a result for "Kabbalistic Tree of Life".
    required = 1 if len(query_words) <= 2 else (len(query_words) * 2 + 2) // 3
    if matched < required:
        return 0.0, str(item.get("title") or "").casefold()
    normalized_query = " ".join(query_words)
    normalized_metadata = " ".join(_commons_search_tokens(metadata_text))
    if normalized_query in normalized_metadata:
        return 100.0 + len(query_words), str(item.get("title") or "").casefold()
    return matched / len(query_words), str(item.get("title") or "").casefold()


def universal_comasonry(query: str, need: int, cue=None) -> list[dict]:
    """Search Universal Co-Masonry's native art-gallery catalog."""
    ranked = []
    for item in _load_universal_comasonry_catalog():
        score, title = _universal_comasonry_match_score(query, item)
        if score:
            ranked.append((score, title, item))
    ranked.sort(key=lambda row: (-row[0], row[1]))
    selected = [row[2] for row in ranked[:max(need * 2, need)]]
    # Do not make a user wait for the weekly background crawl before captions
    # are useful. Enrich only the small set actually being returned.
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(selected) or 1)) as executor:
        return list(map_work(executor,
            lambda item: item if item.get("detail_enriched")
            else _enrich_universal_comasonry_item(item),
            selected,
        ))


def _clean_url(value: str) -> str:
    value = str(value or "").strip()
    return "https://" + value[7:] if value.startswith("http://") else value


def _clean_description(value) -> str:
    if isinstance(value, dict):
        # Museum APIs commonly return language-keyed maps. Prefer English,
        # then a provider default, before falling back to another language.
        ordered = []
        for key, item in value.items():
            language = str(key).replace("_", "-").casefold()
            priority = 0 if language == "en" or language.startswith("en-") else (
                1 if language in {"def", "default", "und"} else 2
            )
            ordered.append((priority, item))
        value = [item for _priority, item in sorted(ordered, key=lambda row: row[0])]
    if isinstance(value, (list, tuple)):
        for item in value:
            text = _clean_description(item)
            if text:
                return text
        return ""
    text = _HTML_TAG.sub(" ", str(value or ""))
    return " ".join(html.unescape(text).split())


def _harvard_description(record: dict, image: dict | None = None) -> str:
    """Prefer narrative/English context and retain catalog alternate titles."""
    image = image or {}
    narrative = _clean_description(
        record.get("description") or record.get("labeltext")
        or record.get("commentary") or image.get("description")
        or image.get("alttext") or image.get("publiccaption")
    )
    main_title = str(record.get("title") or "").strip().casefold()
    alternate_titles = []
    for title in sorted(
        record.get("titles") or [],
        key=lambda value: _as_int(value.get("displayorder")) or 9999,
    ):
        text = _clean_description(title.get("title"))
        if not text or text.casefold() == main_title:
            continue
        kind = _clean_description(title.get("titletype")) or "Other title"
        alternate_titles.append(f"{kind}: {text}.")
    return " ".join(filter(None, [narrative, *alternate_titles]))


def _as_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _metadata_value(metadata: dict, name: str) -> str:
    value = str((metadata.get(name) or {}).get("value") or "")
    return html.unescape(_HTML_TAG.sub("", value)).strip()


def _commons_artwork_date(metadata: dict) -> str:
    value = _metadata_value(metadata, "DateTimeOriginal")
    # Commons templates sometimes append their QuickStatements import payload
    # to the human-readable date in extmetadata.
    return re.sub(r"\s*date\s+QS:.*$", "", value, flags=re.IGNORECASE).strip()


def _commons_artwork_title(metadata: dict, filename: str) -> str:
    title = _metadata_value(metadata, "ObjectName")
    title = re.split(r"(?:title|label)\s+QS:", title, maxsplit=1, flags=re.IGNORECASE)[0]
    return " ".join(title.split()) or filename


def _commons_search_tokens(value: object) -> list[str]:
    folded = unicodedata.normalize("NFKD", str(value or ""))
    folded = "".join(char for char in folded if not unicodedata.combining(char))
    return [
        token for token in re.findall(r"[a-z0-9]+", folded.casefold())
        if len(token) > 1 and token not in _COMMONS_SEARCH_STOPWORDS
    ]


def _commons_stem(token: str) -> str:
    """Fold common English inflections without a language-model dependency."""
    if len(token) > 5 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 5 and token.endswith("ing"):
        base = token[:-3]
        return base[:-1] if len(base) > 2 and base[-1:] == base[-2:-1] else base
    if len(token) > 4 and token.endswith("ed"):
        base = token[:-2]
        return base[:-1] if len(base) > 2 and base[-1:] == base[-2:-1] else base
    if len(token) > 4 and token.endswith("es"):
        return token[:-2]
    if len(token) > 3 and token.endswith("s"):
        return token[:-1]
    return token


def _commons_word_matches(query_word: str, metadata_word: str) -> bool:
    if query_word == metadata_word:
        return True
    if _commons_stem(query_word) == _commons_stem(metadata_word):
        return True
    # Match Elasticsearch AUTO-style typo tolerance: no edits for very short
    # words, roughly one for ordinary words, and two only for longer words.
    cutoff = 84 if max(len(query_word), len(metadata_word)) >= 7 else 86
    if min(len(query_word), len(metadata_word)) < 4:
        return False
    if fuzz is not None:
        return fuzz.ratio(query_word, metadata_word) >= cutoff
    return difflib.SequenceMatcher(None, query_word, metadata_word).ratio() >= cutoff / 100


def commons_metadata_is_relevant(query: str, metadata_text: str) -> bool:
    """Require conservative fuzzy query coverage in Commons metadata."""
    query_words = list(dict.fromkeys(_commons_search_tokens(query)))
    metadata_words = list(dict.fromkeys(_commons_search_tokens(metadata_text)))
    if not query_words or not metadata_words:
        return False
    matched = sum(
        any(_commons_word_matches(query_word, word) for word in metadata_words)
        for query_word in query_words
    )
    # A single subject/name must occur. Longer natural-language searches may
    # omit function words and tolerate one unmatched concept, but a lone match
    # such as "Peter" is insufficient for "Peter escapes from prison".
    required = 1 if len(query_words) <= 2 else max(2, (len(query_words) + 1) // 2)
    return matched >= required


def _commons_metadata_text(
    page: dict, info: dict, fields: tuple[str, ...] = _COMMONS_METADATA_FIELDS,
) -> str:
    metadata = info.get("extmetadata") or {}
    return " ".join(filter(None, (
        str(page.get("title") or "").removeprefix("File:").replace("_", " "),
        *(_metadata_value(metadata, name) for name in fields),
    )))


def _commons_item_metadata_is_relevant(query: str, page: dict, info: dict) -> bool:
    """Do not let a broad Commons category create an otherwise unsupported hit."""
    primary = _commons_metadata_text(page, info, _COMMONS_PRIMARY_METADATA_FIELDS)
    if not commons_metadata_is_relevant(query, primary):
        return False
    return commons_metadata_is_relevant(query, _commons_metadata_text(page, info))


_COMMONS_DPLA_NUMBERED_PAGE = re.compile(
    r"^(?P<parent>.+?)\s+-\s+DPLA\s+-\s[0-9a-f]{16,}\s+"
    r"\(page\s+\d+\)\.(?:jpe?g|png|webp)$",
    re.IGNORECASE,
)
_COMMONS_PAGE_VISUAL_CUE = re.compile(
    r"\b(?:illustrat(?:ion|ed)|plate|frontispiece|diagram|map|drawing|"
    r"photograph|portrait|depict(?:s|ed|ing)?|painting|engraving|etching|"
    r"woodcut|lithograph|print)\b",
    re.IGNORECASE,
)


def _commons_catalog_fold(value: object) -> str:
    folded = unicodedata.normalize("NFKD", str(value or ""))
    folded = "".join(char for char in folded if not unicodedata.combining(char))
    return " ".join(re.findall(r"[a-z0-9]+", folded.casefold()))


def _commons_is_unsubstantiated_document_page(page: dict, info: dict) -> bool:
    """Reject inherited DPLA book pages lacking page-level visual evidence."""
    title = str(page.get("title") or "").removeprefix("File:").replace("_", " ")
    match = _COMMONS_DPLA_NUMBERED_PAGE.fullmatch(title)
    if not match:
        return False
    metadata = info.get("extmetadata") or {}
    # Explicit depiction fields are page-level evidence even if the surrounding
    # DPLA import otherwise repeats only the parent document's metadata.
    if any(_metadata_value(metadata, field) for field in (
        "DepictedPeople", "DepictedPlace",
    )):
        return False

    parent = _commons_catalog_fold(match.group("parent"))
    for field in ("ObjectName", "ImageDescription", "Description"):
        value = _commons_catalog_fold(_metadata_value(metadata, field))
        # Remove the inherited work title before looking for visual cues. A
        # book called "Illustrations of ..." must not make every page eligible.
        residual = value.replace(parent, " ") if parent else value
        if _COMMONS_PAGE_VISUAL_CUE.search(residual):
            return False
    return True


def _commons_met_object_key(metadata: dict) -> str:
    """Identify multiple Met photographs of one accessioned object."""
    categories = _metadata_value(metadata, "Categories")
    match = re.search(r"\bMET\s+([0-9][0-9A-Za-z.\-]+)", categories)
    return f"met:{match.group(1).casefold()}" if match else ""


def _commons_file_view_order(title: str) -> tuple[int, str]:
    """Met's lower DT asset is normally the primary/front object view."""
    match = re.search(r"\bDT(\d+)\b", title, re.IGNORECASE)
    return (int(match.group(1)), title.casefold()) if match else (10**12, title.casefold())


def _query_centered_excerpt(value: str, query: str, limit: int = 700) -> str:
    """Keep the part of a long description that explains its search match."""
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    query_words = list(dict.fromkeys(_commons_search_tokens(query)))
    match = next((
        candidate for candidate in re.finditer(r"[\w']+", text, re.UNICODE)
        if any(
            _commons_word_matches(query_word, candidate.group(0).casefold())
            for query_word in query_words
        )
    ), None)
    if match is None or match.start() < limit * 2 // 3:
        return text[:limit].rsplit(" ", 1)[0] + "…"

    # Include the matching sentence, one sentence of setup, and one following
    # sentence when space permits. This is much more useful to a human judge
    # than always returning the first N characters of a catalog essay.
    start = text.rfind(".", 0, match.start())
    if start > 0:
        previous = text.rfind(".", 0, start)
        start = previous + 1 if previous >= 0 else 0
    else:
        start = 0
    end = text.find(".", match.end())
    if end >= 0:
        following = text.find(".", end + 1)
        end = following + 1 if following >= 0 else end + 1
    else:
        end = min(len(text), start + limit)
    excerpt = text[start:end].strip()
    if len(excerpt) > limit:
        excerpt = excerpt[:limit].rsplit(" ", 1)[0] + "…"
    return excerpt


def _reusable_commons_license(value: str) -> bool:
    folded = str(value or "").lower().replace("-", " ")
    return any(mark in folded for mark in (
        "public domain", "cc0", "cc by", "pdm",
    ))


def parse_museum_commons_response(
    data: dict, need: int, query: str | None = None, *, collection: str = "commons",
) -> list[dict]:
    """Parse reusable files and verify any requested museum against the file metadata."""
    out = []
    object_positions: dict[str, int] = {}
    object_orders: dict[str, tuple[int, str]] = {}
    pages = (((data or {}).get("query") or {}).get("pages") or {}).values()
    if collection != "commons":
        pages = sorted(pages, key=lambda page: page.get("index", 0))
    for page in pages:
        try:
            info = (page.get("imageinfo") or [{}])[0]
            if info.get("mime") not in ("image/jpeg", "image/png", "image/webp"):
                continue
            metadata = info.get("extmetadata") or {}
            if _commons_is_unsubstantiated_document_page(page, info):
                continue
            if query is not None and not _commons_item_metadata_is_relevant(
                query, page, info
            ):
                continue
            license_name = _metadata_value(metadata, "LicenseShortName")
            if not _reusable_commons_license(license_name):
                continue
            if collection != "commons":
                institutions = {row.get("title") for row in page.get("templates", [])}
                if institutions.isdisjoint(_COMMONS_INSTITUTIONS[collection]):
                    continue
                if license_name.casefold() not in {"public domain", "pdm", "cc0", "cc0 1.0"}:
                    continue
            image_url = _clean_url(info.get("url") or "")
            if not image_url:
                continue
            full_description = (
                _metadata_value(metadata, "ImageDescription")
                or _metadata_value(metadata, "Description")
            )
            item = {
                "source": "commons",
                "source_id": str(page.get("title") or ""),
                "title": str(page.get("title") or "Untitled").removeprefix("File:"),
                "artist": _metadata_value(metadata, "Artist")[:160],
                "date": _commons_artwork_date(metadata),
                "medium": _metadata_value(metadata, "ObjectName")
                    or _metadata_value(metadata, "Credit")[:160],
                "description": _query_centered_excerpt(
                    full_description, query or "", 700
                ),
                "license": license_name,
                "page_url": _clean_url(info.get("descriptionurl") or ""),
                "image_url": image_url,
                "thumb_url": _clean_url(info.get("thumburl") or image_url),
                "width": _as_int(info.get("width")),
                "height": _as_int(info.get("height")),
            }
            if collection != "commons":
                item.update(
                    source=collection, source_id=f"commons:{page['pageid']}",
                    title=_commons_artwork_title(metadata, item["title"]),
                    medium="", image_delivery="commons",
                    search_text={"File name": item["title"]},
                    coverage_note="Searched public-domain images on Wikimedia Commons (partial collection)",
                )
            object_key = _commons_met_object_key(metadata)
            view_order = _commons_file_view_order(str(page.get("title") or ""))
            if object_key and object_key in object_positions:
                if view_order < object_orders[object_key]:
                    out[object_positions[object_key]] = item
                    object_orders[object_key] = view_order
                continue
            if object_key:
                object_positions[object_key] = len(out)
                object_orders[object_key] = view_order
            out.append(item)
        except (KeyError, TypeError, ValueError):
            continue
    return out[:need * 2]


def _commons_search_params(structured_query: str, limit: int) -> dict:
    return {
        "action": "query", "generator": "search", "gsrsearch": structured_query,
        "gsrnamespace": "6", "gsrlimit": str(limit),
        "prop": "imageinfo", "iiprop": "url|size|mime|extmetadata",
        "iiurlwidth": "1024", "format": "json",
    }


def museum_commons(query: str, need: int, cue=None) -> list[dict]:
    """Search only structured, reusable Commons collection objects."""
    import sources
    params = _commons_search_params(
        f"{query} filetype:bitmap haswbstatement:P195 haswbstatement:P180",
        min(max(need * 5, 30), 50),
    )
    url = "https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(params)
    return parse_museum_commons_response(
        sources._get_json(url, "commons_museum") or {}, need, query
    )


def _search_commons_collection(collection: str, query: str, need: int) -> list[dict]:
    import sources
    if not _commons_search_tokens(query):
        return []
    institutions = "|".join(_COMMONS_INSTITUTIONS[collection])
    params = _commons_search_params(f'{query} filetype:bitmap hastemplate:"{institutions}"', 50)
    params.update(prop="imageinfo|templates", tltemplates=institutions, tllimit="max")
    results = {}
    offset = 0
    while True:
        url = "https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(params)
        data = sources._get_json(url, "commons_collection", required=True, timeout=15, attempts=2)
        for item in parse_museum_commons_response(data, need, query, collection=collection):
            results.setdefault(item["source_id"], item)
            if len(results) >= need:
                return list(results.values())
        continuation = data.get("continue") or {}
        next_offset = _as_int(continuation.get("gsroffset"))
        if next_offset <= offset:
            break
        offset = next_offset
        params.update(continuation)
    return list(results.values())


def search_with_commons_fallback(collection, primary, query, need, cue=None):
    """Search public alternatives when the native catalogue is unavailable."""
    import sources
    if need <= 0:
        return []
    try:
        return primary(query, need, cue)
    except sources.CollectionRequestError as primary_error:
        try:
            items = _search_commons_collection(collection, query, need)
        except sources.CollectionRequestError as mirror_error:
            detail = f"Wikimedia Commons fallback failed ({mirror_error})."
        else:
            if items:
                return items
            detail = "No matching public-domain image found on Wikimedia Commons."
        if collection == "yale":
            try:
                items = _search_yale_iiif(query, need)
            except sources.CollectionRequestError as manifest_error:
                detail += f" Yale IIIF fallback failed ({manifest_error})."
            else:
                if items:
                    return items
                detail += " No matching public-domain Yale image found through Wikidata."
        raise RuntimeError(f"{primary_error}. {detail}") from primary_error


def _is_getty_cc0(value: str) -> bool:
    return str(value or "").strip().rstrip("/") in GETTY_CC0_LICENSES


def parse_getty_response(data: dict, need: int) -> list[dict]:
    """Convert Getty's ranked Open Content search records into shared results."""
    out = []
    for record in (data or {}).get("data", []):
        try:
            manifest = record.get("manifest") or {}
            image_id = str(manifest.get("thumbUuid") or "").strip()
            # Getty's Open Content filter is the first gate; independently
            # validate the returned representative image's machine-readable
            # license before exposing its deterministic IIIF URL.
            if not image_id or not _is_getty_cc0(manifest.get("license")):
                continue
            producers = record.get("producers") or []
            artist = "; ".join(filter(None, (
                str(producer.get("primary_name") or "").strip()
                for producer in producers[:3]
            )))
            source_id = str(record.get("id") or "").rsplit("/", 1)[-1]
            slug = str(record.get("slug_with_path") or "").strip()
            image_base = f"{GETTY_IIIF_IMAGE_URL}/{image_id}"
            out.append({
                "source": "getty", "source_id": source_id,
                "title": str(record.get("primary_name") or "Untitled"),
                "artist": artist, "date": str(record.get("date_created") or ""),
                "medium": "; ".join(str(value) for value in
                                    (record.get("culture") or [])[:2]),
                "license": "CC0",
                "page_url": GETTY_COLLECTION_URL + slug if slug else "",
                "image_url": f"{image_base}/full/max/0/default.jpg",
                # Getty's manifest thumbnail is often only large enough for a
                # 1x card. Request a bounded IIIF derivative that remains crisp
                # at the gallery's maximum width on a 2x display.
                "thumb_url": f"{image_base}/full/!1200,1200/0/default.jpg",
                "width": 0, "height": 0,
                # Parent records represent albums, manuscripts, or volumes.
                # Their search hit can come from a child image while the
                # manifest thumbnail is only the cover. Resolve these after
                # parsing so we can return the matching child canvas instead.
                "_getty_is_parent": bool(record.get("is_parent")),
                "_getty_manifest_url": _clean_url(manifest.get("url") or ""),
                "_getty_manifest_items": _as_int(manifest.get("numItems")),
            })
        except (KeyError, TypeError, ValueError):
            continue
        if len(out) >= need * 2:
            break
    return out


def _iiif_language_text(value: object) -> str:
    if isinstance(value, dict):
        preferred = value.get("en") or value.get("none") or value.get("@none")
        if preferred is None and value:
            preferred = next(iter(value.values()))
        return _iiif_language_text(preferred)
    if isinstance(value, (list, tuple)):
        return " ".join(filter(None, (_iiif_language_text(item) for item in value)))
    return " ".join(str(value or "").split())


def _getty_manifest_matching_page(manifest: dict, query: str) -> dict | None:
    """Select one coherently matching child canvas from a Getty IIIF volume."""
    query_words = list(dict.fromkeys(_commons_search_tokens(query)))
    if not query_words:
        return None
    canvases = {
        str(canvas.get("id") or ""): canvas
        for canvas in manifest.get("items") or []
        if isinstance(canvas, dict) and canvas.get("id")
    }
    labeled_canvases = []

    def visit_range_item(value: dict) -> None:
        if not isinstance(value, dict):
            return
        if value.get("type") == "Canvas":
            canvas = canvases.get(str(value.get("id") or ""))
            label = _iiif_language_text(value.get("label"))
            if canvas and label:
                labeled_canvases.append((label, canvas))
            return
        for child in value.get("items") or []:
            visit_range_item(child)

    for structure in manifest.get("structures") or []:
        visit_range_item(structure)
    if not labeled_canvases:
        labeled_canvases = [
            (_iiif_language_text(canvas.get("label")), canvas)
            for canvas in canvases.values()
            if _iiif_language_text(canvas.get("label")) not in {"", "Main View"}
        ]

    matches = []
    for label, canvas in labeled_canvases:
        label_words = list(dict.fromkeys(_commons_search_tokens(label)))
        # Every query concept must occur in the same child label. This avoids
        # treating "Sun-lodge" on one page and "Buffalo-stones" on another as
        # a coherent result for "Aztec Sun Stone".
        if label_words and all(
            any(_commons_word_matches(query_word, word) for word in label_words)
            for query_word in query_words
        ):
            matches.append((len(label_words), label.casefold(), label, canvas))
    if not matches:
        return None
    _length, _folded, label, canvas = min(matches)
    annotations = (canvas.get("items") or [{}])[0].get("items") or []
    body = (annotations[0].get("body") or {}) if annotations else {}
    if body.get("type") == "Choice":
        body = (body.get("items") or [{}])[0]
    image_url = _clean_url(body.get("id") or "")
    if not image_url:
        return None
    thumb_url = image_url.replace(
        "/full/max/0/default.", "/full/!1200,1200/0/default."
    )
    return {
        "title": label,
        "image_url": image_url,
        "thumb_url": thumb_url,
        "canvas_id": str(canvas.get("id") or "").rsplit("/", 1)[-1],
    }


def _getty_linked_art_query_context(record: dict, query: str) -> str:
    """Expose the bounded Linked Art passage that caused a Getty search hit."""
    query_words = list(dict.fromkeys(_commons_search_tokens(query)))
    if not query_words:
        return ""
    candidates = []

    def walk(value):
        if isinstance(value, dict):
            for raw_text in (value.get("content"), value.get("_label")):
                content = _clean_description(raw_text)
                if not content:
                    continue
                words = _commons_search_tokens(content)
                matched = {
                    query_word for query_word in query_words
                    if any(_commons_word_matches(query_word, word) for word in words)
                }
                if matched:
                    candidates.append((len(matched), len(content), content))
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(record)
    if not candidates:
        return ""
    _matched, _length, text = max(
        candidates, key=lambda row: (row[0], -row[1], row[2].casefold())
    )
    excerpt = _query_centered_excerpt(text, query, 900) or text[:900]
    return excerpt


def getty(query: str, need: int, cue=None) -> list[dict]:
    """Search Getty's website index for independently verified CC0 images."""
    import sources
    url = GETTY_SEARCH_URL + "?" + urllib.parse.urlencode({
        "q": query, "from": 0, "size": min(max(need * 4, 40), 100),
        "open_content": "true", "images": "true", "is_standalone": "true",
    })
    items = parse_getty_response(sources._get_json(url, "getty") or {}, need * 2)

    def resolve_parent(item):
        if not item.get("_getty_is_parent"):
            return item
        manifest_url = item.get("_getty_manifest_url") or ""
        if not manifest_url or item.get("_getty_manifest_items", 0) <= 1:
            return None
        try:
            page = _getty_manifest_matching_page(
                sources._get_json(manifest_url, "getty_manifest") or {}, query
            )
        except (OSError, ValueError):
            page = None
        if not page:
            return None
        canvas_id = page.pop("canvas_id")
        item.update(page)
        item["source_id"] = f'{item["source_id"]}:{canvas_id}'
        return item

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(items) or 1)) as pool:
        items = [item for item in map_work(pool, resolve_parent, items) if item]

    def fetch_description_and_context(item):
        description = ""
        try:
            document = _universal_comasonry_fetch_text(item.get("page_url") or "")
            description = parse_getty_detail_page(document)
        except (OSError, ValueError):
            pass
        context = ""
        source_id = str(item.get("source_id") or "")
        if re.fullmatch(
            r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",
            source_id,
        ):
            try:
                detail_url = (
                    "https://data.getty.edu/museum/collection/object/" + source_id
                )
                detail = sources._get_json(detail_url, "getty_detail") or {}
                context = _getty_linked_art_query_context(detail, query)
            except (OSError, ValueError):
                pass
        return description, context

    count = min(need, len(items))
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, count or 1)) as pool:
        descriptions = [future.result() for future in [submit(pool, fetch_description_and_context, value) for value in items[:count]]]
    for item, (description, context) in zip(items, descriptions):
        item["description"] = description
        if context:
            item["search_text"] = {
                "Provider record": context,
                "Description": description,
            }
    for item in items:
        item.pop("_getty_is_parent", None)
        item.pop("_getty_manifest_url", None)
        item.pop("_getty_manifest_items", None)
    return items


def _loc_image_candidate(value: str) -> tuple[int, int, str] | None:
    value = _clean_url(value)
    match = _LOC_IMAGE_SIZE.search(value)
    bare = value.split("#", 1)[0]
    if not bare.lower().endswith(_RASTER_SUFFIXES):
        return None
    height, width = (int(part) for part in match.groups()) if match else (0, 0)
    return width, height, bare


def _loc_is_multipage_text_document(record: dict) -> bool:
    """Return whether LOC can only offer a document-level text match.

    LOC's ``/photos/`` index includes digitized books because their scans are
    images.  A query can therefore match anywhere in a book's OCR while the
    returned image is merely its cover or another representative page.  Until
    we can identify and return the particular illustrated page that matched,
    such records are not image-search candidates.
    """
    item = record.get("item") or {}
    formats = {
        str(value).strip().lower()
        for value in (item.get("format") or [])
        if str(value).strip()
    }
    original_formats = {
        str(value).strip().lower()
        for value in (record.get("original_format") or [])
        if str(value).strip()
    }
    is_text_catalog_record = "text" in formats or "book" in original_formats
    if not is_text_catalog_record:
        return False

    for resource in record.get("resources") or []:
        if not isinstance(resource, dict):
            continue
        has_fulltext = bool(
            resource.get("fulltext_file")
            or resource.get("fulltext_derivative")
            or resource.get("text_file")
        )
        if has_fulltext and _as_int(resource.get("files")) > 1:
            return True
    return False


def _loc_is_text_only_catalog_card(record: dict) -> bool:
    """Reject explicit catalog-card scans without guessing from pixels or OCR."""
    item = record.get("item") or {}

    def strings(value):
        if isinstance(value, dict):
            for key, child in value.items():
                yield str(key)
                yield from strings(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                yield from strings(child)
        elif value is not None:
            yield str(value)

    genres = {
        " ".join(value.casefold().split())
        for value in strings((
            record.get("genre"), record.get("subject"),
            item.get("genre"), item.get("subjects"),
        ))
    }
    classified_as_card = "card catalogs" in genres or "card catalog" in genres
    if not classified_as_card:
        return False

    captions = " ".join(
        str(resource.get("caption") or "")
        for resource in record.get("resources") or []
        if isinstance(resource, dict)
    ).casefold()
    notes = " ".join(strings((record.get("notes"), item.get("notes")))).casefold()
    source_collection = " ".join(strings((
        record.get("source_collection"), item.get("source_collection"),
    ))).casefold()
    return (
        "card catalog" in captions
        or "digitized catalog card" in notes
        or "card catalog" in source_collection
    )


def parse_loc_response(data: dict, need: int) -> list[dict]:
    """Convert a loc.gov photo-search response into shared result records."""
    out = []
    for record in (data or {}).get("results", []):
        try:
            if record.get("access_restricted") or not record.get("digitized"):
                continue
            if _loc_is_multipage_text_document(record):
                continue
            if _loc_is_text_only_catalog_card(record):
                continue
            images = [candidate for candidate in (
                _loc_image_candidate(url) for url in record.get("image_url") or []
            ) if candidate]
            if not images:
                continue
            width, height, image_url = max(images, key=lambda item: item[0] * item[1])
            _, _, thumb_url = min(
                images, key=lambda item: abs(max(item[0], item[1]) - 1024)
            )
            item = record.get("item") or {}
            rights = str(
                item.get("rights_advisory") or item.get("rights_information") or ""
            ).strip()
            rights_folded = rights.lower()
            if "public domain" in rights_folded:
                license_name = "Public domain"
            elif "no known restrictions" in rights_folded:
                license_name = "No known restrictions"
            else:
                license_name = rights or "Check Library of Congress rights"
            contributors = item.get("contributors") or record.get("contributor") or []
            medium = item.get("medium") or item.get("mediums") or []
            if isinstance(medium, list):
                medium = "; ".join(str(value) for value in medium[:2])
            source_id = str(item.get("id") or record.get("id") or "")
            page_url = _clean_url(record.get("url") or record.get("id") or "")
            out.append({
                "source": "loc", "source_id": source_id,
                "title": str(record.get("title") or item.get("title") or "Untitled"),
                "artist": str(contributors[0] if contributors else ""),
                "date": str(item.get("date") or record.get("date") or ""),
                "medium": str(medium or ""), "license": license_name,
                "description": _clean_description(record.get("description")),
                "search_text": {
                    "Description": record.get("description"),
                    "Subject": record.get("subject") or item.get("subjects"),
                    "Notes": record.get("notes") or item.get("notes"),
                    "Other title": item.get("other_titles"),
                    "Genre": record.get("genre") or item.get("genre"),
                },
                "page_url": page_url, "image_url": image_url,
                "thumb_url": thumb_url, "width": width, "height": height,
                # Search responses generally expose a derivative; the item
                # page is the reliable route to every downloadable file.
                "requires_source_visit": True,
            })
        except (KeyError, TypeError, ValueError):
            continue
        if len(out) >= need * 2:
            break
    return out


def loc(query: str, need: int, cue=None) -> list[dict]:
    import sources
    url = "https://www.loc.gov/photos/?" + urllib.parse.urlencode({
        # Fetch extra candidates because document-level OCR matches are
        # intentionally discarded below.
        "q": query, "fo": "json", "c": min(max(need * 4, 40), 100),
        "fa": "online-format:image",
    })
    return parse_loc_response(sources._get_json(url, "loc") or {}, need)


_MANDRAGORE_KEYWORD_LINK = re.compile(
    r'"UD_DESCRIPTEUR"\s*,\s*"((?:[^"\\]|\\.)*)"'
)
_MANDRAGORE_RESULT_COUNT = re.compile(r"([\d\s \xa0]+)\s+résultats?")
_MANDRAGORE_FOLIO = re.compile(
    r"^(?:(?i:f\.|p\.|fragm\.|pièce|rouleau|contreplat|plat|garde|bulle|sceau)"
    r"|[IVXLC]+$|\d)"
)
_MANDRAGORE_DATE = re.compile(r"\d|siècle", re.IGNORECASE)
_MANDRAGORE_QUALIFIER = re.compile(r"\s*\([^)]*\)\s*$")


class _MandragoreKeywordParser(HTMLParser):
    """Pair each thesaurus label with the French keyword it searches."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_label = False
        self.label: list[str] = []
        self.matches: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs):
        values = {str(name).lower(): str(value or "") for name, value in attrs}
        if tag.lower() == "section":
            self.label = []
        elif tag.lower() == "h2":
            self.in_label = True
        elif tag.lower() == "a":
            match = _MANDRAGORE_KEYWORD_LINK.search(values.get("href", ""))
            if match:
                keyword = re.sub(r"\\(.)", r"\1", match.group(1))
                label = " ".join("".join(self.label).split())
                self.matches.append((label, keyword))

    def handle_data(self, data: str):
        if self.in_label:
            self.label.append(data)

    def handle_endtag(self, tag: str):
        if tag.lower() == "h2":
            self.in_label = False


class _MandragoreResultsParser(HTMLParser):
    """Extract decoration-unit records from a Mandragore result list."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.records: list[dict] = []
        self.current: dict | None = None
        self.results_depth = 0
        self.in_title = False
        self.field: list[str] | None = None

    def handle_starttag(self, tag: str, attrs):
        values = {str(name).lower(): str(value or "") for name, value in attrs}
        element_id = values.get("id", "")
        if tag.lower() == "section" and (self.results_depth or element_id == "results-list"):
            self.results_depth += 1
        if not self.results_depth:
            return
        if tag.lower() == "input" and element_id.startswith("consult-"):
            self.current = {"ark": values.get("value", ""), "fields": []}
            self.records.append(self.current)
        elif not self.current:
            return
        elif tag.lower() == "input" and element_id.startswith("mirador-"):
            self.current["canvas"] = values.get("value", "")
        elif tag.lower() == "h1":
            self.in_title = True
            self.current["title"] = ""
        elif tag.lower() == "li":
            self.field = []

    def handle_data(self, data: str):
        if self.in_title and self.current is not None:
            self.current["title"] += data
        elif self.field is not None:
            self.field.append(data)

    def handle_endtag(self, tag: str):
        if tag.lower() == "section" and self.results_depth:
            self.results_depth -= 1
            if not self.results_depth:
                self.current, self.field = None, None
        elif tag.lower() == "h1":
            self.in_title = False
        elif tag.lower() == "li" and self.field is not None and self.current:
            text = " ".join("".join(self.field).split())
            if text:
                self.current["fields"].append(text)
            self.field = None


def parse_mandragore_keyword_matches(document: str, term: str) -> list[tuple[str, str]]:
    """Return (thesaurus label, French keyword) pairs naming exactly ``term``.

    The thesaurus lookup is a substring search over labels in five languages,
    so "dragon" also returns "Chevalier au Dragon".  Only a label equal to the
    term, optionally after a trailing qualifier such as "(non identifié)",
    is a translation.
    """
    from relevance_terms import fold
    wanted = fold(term)
    parser = _MandragoreKeywordParser()
    parser.feed(document or "")
    matches = []
    seen = set()
    for label, keyword in parser.matches:
        if not keyword or keyword in seen:
            continue
        if wanted not in {fold(label), fold(_MANDRAGORE_QUALIFIER.sub("", label))}:
            continue
        seen.add(keyword)
        matches.append((label, keyword))
    return matches[:MANDRAGORE_MAX_KEYWORDS]


def _mandragore_creation_unit(value: str) -> dict:
    """Split "Shelfmark - Artist - Place - Date" from a creation unit line."""
    parts = [part.strip() for part in value.split(" - ") if part.strip()]
    unit = {"artist": "", "place": "", "date": ""}
    if len(parts) > 1 and _MANDRAGORE_DATE.search(parts[-1]):
        unit["date"] = parts.pop()
    if len(parts) > 1:
        artist = parts[1]
        unit["artist"] = "" if artist.casefold().startswith("artiste non identifi") else artist
    if len(parts) > 2:
        unit["place"] = ", ".join(parts[2:])
    return unit


def parse_mandragore_results(document: str) -> tuple[list[dict], int, int]:
    """Convert one result page into records, its row count, and the total."""
    parser = _MandragoreResultsParser()
    parser.feed(document or "")
    count_match = _MANDRAGORE_RESULT_COUNT.search(document or "")
    total = int(re.sub(r"\D", "", count_match.group(1))) if count_match else 0
    out = []
    for record in parser.records:
        ark = record.get("ark", "").strip()
        canvas = record.get("canvas", "").strip()
        # Undecorated or undigitized units carry an empty Mirador canvas and
        # a generic placeholder in place of an IIIF image.
        if not ark.startswith("ark:/") or not canvas.startswith("ark:/"):
            continue
        fields = {}
        for text in record.get("fields", []):
            name, separator, value = text.partition(" : ")
            if not separator:
                name, separator, value = text.partition(":")
            if separator:
                fields[name.strip()] = value.strip()
        heading = " ".join(record.get("title", "").split())
        folio, separator, subject = heading.partition(", ")
        if not separator or not _MANDRAGORE_FOLIO.match(folio):
            folio, subject = "", heading
        manuscript = fields.get("Manuscrit", "")
        unit = _mandragore_creation_unit(fields.get("Unité de création", ""))
        illuminated_text = fields.get("Texte enluminé", "")
        location = ", ".join(filter(None, (manuscript, folio)))
        iiif = f"{MANDRAGORE_BASE_URL}/iiif/{canvas}"
        out.append({
            "source": "mandragore", "source_id": ark,
            "title": subject or "Untitled",
            "artist": unit["artist"], "date": unit["date"],
            "medium": "Manuscript illumination",
            "license": MANDRAGORE_LICENSE,
            "attribution": "Bibliothèque nationale de France"
                           + (f", {location}" if location else ""),
            "description": ". ".join(filter(None, (
                "Bibliothèque nationale de France"
                + (f", {location}" if location else ""),
                illuminated_text, unit["place"],
            ))),
            "search_text": {
                "Manuscript": manuscript,
                "Illuminated text": illuminated_text,
                "Place": unit["place"],
            },
            "page_url": f"{MANDRAGORE_BASE_URL}/{ark}",
            # Gallica's own IIIF host blocks non-browser clients; Mandragore
            # proxies the same IIIF 1.1 service, where "native" is the format.
            "image_url": f"{iiif}/full/full/0/native.jpg",
            "thumb_url": f"{iiif}/full/800,/0/native.jpg",
            "width": 0, "height": 0,
        })
    return out, len(parser.records), total


def _mandragore_fetch_text(url: str) -> str:
    import sources
    last_failure = "Collection connection failed"
    for attempt in range(3):
        check_work()
        count("provider_requests")
        try:
            request = urllib.request.Request(url, headers={
                **sources.UA, "Accept": "text/html,application/xhtml+xml",
            })
            with urllib.request.urlopen(request, timeout=network_timeout(30)) as response:
                return response.read().decode("utf-8", "replace")
        except WorkExpired:
            raise
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503):
                last_failure = f"Collection service error (HTTP {exc.code})"
                pause(3 * (attempt + 1))
                continue
            note_failure(f"Collection request failed (HTTP {exc.code})")
            return ""
        except Exception as exc:
            last_failure = ("Collection request timed out" if isinstance(exc, TimeoutError)
                            else "Collection connection failed")
            pause(2 * (attempt + 1))
    note_failure(last_failure)
    return ""


def _mandragore_cached(url: str, parse):
    """Fetch an HTML page once and keep only its parsed, JSON-ready form."""
    import sources
    check_work()
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]
    path = Path(sources.CACHE) / f"mandragore_{digest}.json"
    try:
        with path.open(encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, ValueError):
        pass
    document = _mandragore_fetch_text(url)
    if not document:
        return None
    parsed = parse(document)
    try:
        with path.open("w", encoding="utf-8") as stream:
            json.dump(parsed, stream, ensure_ascii=False)
    except OSError:
        pass
    return parsed


def _mandragore_keywords(term: str) -> list[tuple[str, str]]:
    url = f"{MANDRAGORE_BASE_URL}/exploration/concept/recherche?" + urllib.parse.urlencode({
        "search": term, "langue": "", "termePref": "",
    })
    matches = _mandragore_cached(
        url, lambda document: parse_mandragore_keyword_matches(document, term)
    )
    return [tuple(match) for match in matches or []]


def _mandragore_text_search(text: str):
    return lambda page: f"{MANDRAGORE_BASE_URL}/recherche?" + urllib.parse.urlencode({
        "text": text, "page": page, "size": MANDRAGORE_PAGE_SIZE,
    })


def _mandragore_keyword_search(keywords: list[tuple[str, str]]):
    search_data = json.dumps({
        "formField": [
            {"critere": "UD_DAOEXIST", "value": "true", "operator": "AND"},
            *[
                {"critere": "UD_DESCRIPTEUR", "value": keyword,
                 "exactValue": True, "operator": "OR"}
                for _label, keyword in keywords
            ],
        ],
        "formType": "UD",
    }, ensure_ascii=False)
    return lambda page: f"{MANDRAGORE_BASE_URL}/recherche/avancee?" + urllib.parse.urlencode({
        "searchData": search_data, "page": page, "size": MANDRAGORE_PAGE_SIZE,
    })


def _mandragore_translation_evidence(pairs: list[tuple[str, str]]) -> dict:
    from relevance_terms import fold
    evidence = [
        f"{label} → {keyword}" for label, keyword in pairs
        if fold(label) != fold(keyword)
    ]
    return ({"Query translation (Mandragore thesaurus)": "; ".join(evidence)}
            if evidence else {})


def _mandragore_searches(query: str) -> list[tuple]:
    """Translate a query through Mandragore's multilingual thesaurus.

    Mandragore's search box only matches French keywords, while its thesaurus
    also carries English, German, Italian and Spanish labels.  Returns
    (page URL builder, provider evidence, only-if-nothing-found) searches in
    priority order.  The English label is kept as provider metadata so match
    evidence and all-terms filtering see what each record matched.
    """
    from relevance_terms import STOPWORDS, fold
    keywords = _mandragore_keywords(query)
    if keywords:
        # Keyword indexing is the precise route; the full-text search adds
        # units whose subject names the concept without that keyword.
        french = _MANDRAGORE_QUALIFIER.sub("", keywords[0][1])
        evidence = [
            f"{keyword} ({label})" for label, keyword in keywords
            if fold(label) != fold(keyword)
        ]
        return [
            (_mandragore_keyword_search(keywords),
             {"Mandragore keyword": evidence} if evidence else {}, False),
            (_mandragore_text_search(french),
             _mandragore_translation_evidence([(keywords[0][0], french)]), False),
        ]
    words = list(dict.fromkeys(
        word for word in re.findall(r"[\w'’-]+", query)
        if fold(word) and fold(word) not in STOPWORDS
    ))
    if not 1 < len(words) <= MANDRAGORE_MAX_KEYWORDS:
        return [(_mandragore_text_search(query), {}, False)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(words)) as pool:
        translations = list(map_work(pool, _mandragore_keywords, words))
    pairs = [
        (matches[0][0], _MANDRAGORE_QUALIFIER.sub("", matches[0][1]))
        for matches in translations if matches
    ]
    translated = (_mandragore_text_search(" ".join(keyword for _label, keyword in pairs)),
                  _mandragore_translation_evidence(pairs))
    if len(pairs) == len(words):
        return [(*translated, False), (_mandragore_text_search(query), {}, True)]
    # The full-text search requires every word, so an untranslated English
    # word usually empties it.  Fall back to the translated words alone only
    # when the literal query finds nothing; visual ranking then orders them.
    searches = [(_mandragore_text_search(query), {}, False)]
    if pairs:
        searches.append((*translated, True))
    return searches


def mandragore(query: str, need: int, cue=None) -> list[dict]:
    query = " ".join(str(query or "").split())
    if not query:
        return []
    out = []
    seen = set()
    pages = min(MANDRAGORE_MAX_PAGES, max(1, -(-need // MANDRAGORE_PAGE_SIZE)))
    for page_url, evidence, only_if_empty in _mandragore_searches(query):
        if len(out) >= need or (only_if_empty and out):
            break
        for page in range(1, pages + 1):
            parsed = _mandragore_cached(page_url(page), parse_mandragore_results)
            if not parsed:
                break
            records, rows, total = parsed
            for record in records:
                # Several decoration units on one folio share its page image.
                identities = (record["source_id"], record["image_url"])
                if seen.intersection(identities):
                    continue
                seen.update(identities)
                record["search_text"].update(evidence)
                out.append(record)
            if (len(out) >= need or rows < MANDRAGORE_PAGE_SIZE
                    or page * MANDRAGORE_PAGE_SIZE >= total):
                break
    return out


def _harvard_base_image_url(value: str) -> str:
    # ``_dynmc`` is part of Harvard's IIIF service identifier, not a filename
    # suffix.  Harvard's manifests retain it when appending IIIF operations.
    return _clean_url(value).rstrip("/")


def parse_harvard_response(data: dict, need: int) -> list[dict]:
    """Convert Harvard Art Museums object records into shared results."""
    out = []
    for record in (data or {}).get("records", []):
        try:
            if _as_int(record.get("imagepermissionlevel")) != 0:
                continue
            images = sorted(
                record.get("images") or [],
                key=lambda image: _as_int(image.get("displayorder")) or 9999,
            )
            image = next((value for value in images if value.get("baseimageurl")), {})
            base = _harvard_base_image_url(
                image.get("baseimageurl") or record.get("primaryimageurl") or ""
            )
            if not base:
                continue
            people = record.get("people") or []
            artist = next((
                person.get("displayname") or person.get("name")
                for person in people
                if "artist" in str(person.get("role") or "").lower()
            ), "") or next((
                person.get("displayname") or person.get("name") for person in people
            ), "")
            copyright_name = str(
                image.get("copyright") or record.get("copyright") or ""
            ).strip()
            out.append({
                "source": "harvard",
                "source_id": str(record.get("objectid") or record.get("id") or ""),
                "title": str(record.get("title") or "Untitled"),
                "artist": str(artist or ""), "date": str(record.get("dated") or ""),
                "medium": str(record.get("medium") or record.get("technique")
                              or record.get("classification") or ""),
                "description": _harvard_description(record, image),
                "search_text": {
                    "Description": (
                        record.get("description") or record.get("labeltext")
                        or record.get("commentary")
                    ),
                    "Alternative title": record.get("titles"),
                    "Classification": record.get("classification"),
                    "Culture": record.get("culture"),
                    "Work type": record.get("worktypes"),
                    "Image caption": (
                        image.get("description") or image.get("alttext")
                        or image.get("publiccaption")
                    ),
                },
                "license": copyright_name or "Rights not stated",
                "page_url": _clean_url(record.get("url") or ""),
                "image_url": f"{base}/full/full/0/default.jpg",
                "thumb_url": f"{base}/full/!1024,1024/0/default.jpg",
                "width": _as_int(image.get("width")),
                "height": _as_int(image.get("height")),
            })
        except (KeyError, TypeError, ValueError):
            continue
        if len(out) >= need * 2:
            break
    return out


def _harvard_key() -> str:
    configured = os.environ.get("HARVARD_ART_MUSEUMS_API_KEY", "").strip()
    if configured:
        return configured
    try:
        import keys
        return str(keys.get_key("harvard")
                   or keys.get_key("harvard_art_museums") or "").strip()
    except (ImportError, OSError):
        return ""


def harvard(query: str, need: int, cue=None) -> list[dict]:
    import sources
    api_key = _harvard_key()
    if not api_key:
        raise RuntimeError("Harvard API key is not configured in this app")
    fields = ",".join((
        "objectid", "title", "titles", "people", "dated", "classification", "technique",
        "medium", "primaryimageurl", "images", "url", "copyright",
        "imagepermissionlevel", "description", "labeltext", "commentary",
        "culture", "worktypes",
    ))
    url = "https://api.harvardartmuseums.org/object?" + urllib.parse.urlencode({
        "apikey": api_key, "keyword": query, "hasimage": 1,
        "q": "imagepermissionlevel:0", "size": min(max(need * 2, 20), 100),
        "fields": fields,
    })
    return parse_harvard_response(sources._get_json(url, "harvard") or {}, need)


def _walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


def _first_entity_name(values) -> str:
    for value in values or []:
        entity = value.get("entity") if isinstance(value, dict) else None
        entity = entity or (value if isinstance(value, dict) else {})
        name = entity.get("name") or entity.get("_label")
        if name:
            return str(name)
    return ""


def _linked_art_description(record: dict) -> str:
    """Return an English Linked Art Description statement when present."""
    candidates = []
    statements = [record.get("referred_to_by") or [], record.get("shows") or []]
    for node in _walk_dicts(statements):
        content = _clean_description(node.get("content"))
        classifications = json.dumps(node.get("classified_as") or []).casefold()
        if not content or not (
            "300435416" in classifications or "description" in classifications
        ):
            continue
        languages = json.dumps(node.get("language") or []).casefold()
        candidates.append(("300388277" not in languages, content))
    candidates.sort(key=lambda candidate: candidate[0])
    return candidates[0][1] if candidates else ""


def _linked_art_image(record: dict) -> tuple[str, str, int, int]:
    """Return full image, thumbnail, width and height from Linked Art/IIIF."""
    direct = []
    services = []
    for representation in record.get("representation") or []:
        for node in _walk_dicts(representation):
            width, height = _as_int(node.get("width")), _as_int(node.get("height"))
            for access in node.get("access_point") or []:
                url = _clean_url((access or {}).get("id") or "")
                if not url:
                    continue
                if node.get("type") == "DigitalService" or "iiif" in url.lower():
                    services.append((url.rstrip("/"), width, height))
                elif str(node.get("format") or "").startswith("image/"):
                    direct.append((url, width, height))
    if services:
        base, width, height = services[0]
        return (f"{base}/full/max/0/default.jpg",
                f"{base}/full/!1024,1024/0/default.jpg", width, height)
    if direct:
        url, width, height = max(direct, key=lambda item: item[1] * item[2])
        return url, url, width, height
    return "", "", 0, 0


def parse_yale_record(record: dict) -> dict | None:
    """Convert a reusable YUAG/YCBA Linked Art object into a result."""
    serialized = json.dumps(record, ensure_ascii=False).lower()
    if not any(name.lower() in serialized for name in YALE_MUSEUM_NAMES):
        return None
    reusable_markers = (
        "public domain", "creativecommons.org/publicdomain", "cc0",
        "creativecommons.org/licenses/by/", "rightsstatements.org/vocab/noc",
    )
    if not any(marker in serialized for marker in reusable_markers):
        return None
    image_url, thumb_url, width, height = _linked_art_image(record)
    if not image_url:
        return None
    production = record.get("produced_by") or {}
    artist = ""
    for activity in production.get("part") or [production]:
        artist = _first_entity_name(activity.get("carried_out_by") or [])
        if artist:
            break
    timespan = production.get("timespan") or {}
    date = str(timespan.get("_label") or "")
    medium = _first_entity_name(record.get("classified_as") or [])
    data_url = _clean_url(record.get("id") or "")
    page_url = data_url.replace("/data/", "/view/", 1)
    return {
        "source": "yale", "source_id": data_url.rsplit("/", 1)[-1],
        "title": str(record.get("_label") or "Untitled"),
        "artist": artist, "date": date, "medium": medium,
        "description": _linked_art_description(record),
        "search_text": {
            "Names": record.get("identified_by"),
            "Description": record.get("referred_to_by"),
            "Classification": record.get("classified_as"),
            "Subject": record.get("shows") or record.get("about"),
        },
        "license": "Reusable / public domain",
        "page_url": page_url, "image_url": image_url,
        "thumb_url": thumb_url, "width": width, "height": height,
    }


@contextmanager
def _open_yale_session(request, timeout):
    port = int(os.environ["SEARCH_YALE_SESSION_PORT"])
    key = os.environ["SEARCH_YALE_SESSION_KEY"]
    path = "/catalogue?" + urllib.parse.urlencode({"url": request.full_url})
    deadline = time.monotonic() + timeout
    with closing(HTTPConnection("127.0.0.1", port, timeout=timeout)) as connection:
        connection.request("GET", path, headers={"Authorization": f"Bearer {key}"})
        # Stay cancellable while the user is completing Yale's check.
        while True:
            check_work()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Yale LUX browser session timed out")
            if select.select([connection.sock], [], [], min(remaining, 0.2))[0]:
                break
        with connection.getresponse() as response:
            if response.status >= 400:
                raise urllib.error.HTTPError(request.full_url, response.status, response.reason,
                                             response.headers, None)
            yield response


def _get_yale_json(url):
    import sources

    if os.environ.get("SEARCH_YALE_SESSION_PORT") and os.environ.get("SEARCH_YALE_SESSION_KEY"):
        return sources._get_json(url, "yale", required=True, timeout=105, attempts=1,
                                 open_request=_open_yale_session)
    return sources._get_json(url, "yale", required=True, timeout=12, attempts=1)


def yale(query: str, need: int, cue=None) -> list[dict]:
    """Search only the two Yale art museums and retain reusable images."""
    import sources
    museum_filter = {"OR": [
        {"memberOf": {"name": name}} for name in YALE_MUSEUM_NAMES
    ]}
    search = {"AND": [
        {"hasDigitalImage": 1}, {"text": query}, museum_filter,
    ]}
    url = YALE_SEARCH_URL + "?" + urllib.parse.urlencode({
        "q": json.dumps(search, separators=(",", ":")),
    })
    data = _get_yale_json(url)
    out = []
    for reference in data.get("orderedItems") or []:
        record_url = _clean_url((reference or {}).get("id") or "")
        if not record_url:
            continue
        try:
            record = _get_yale_json(record_url)
        except sources.CollectionRequestError as exc:
            if exc.status == 404:
                continue
            if out:
                for result in out:
                    result["coverage_note"] = "Some Yale catalogue records could not be retrieved"
                break
            raise
        item = parse_yale_record(record)
        if item:
            out.append(item)
        if len(out) >= need * 2:
            break
    return out


def _parse_yale_manifest(
    manifest: dict, museum: str, object_id: str, index_text: list[str],
) -> dict | None:
    """Read the primary image and its reuse rights from Yale's IIIF manifest."""
    try:
        canvas = manifest["items"][0]
        image = canvas["items"][0]["items"][0]["body"]
        if image.get("type") != "Image":
            return None
    except (AttributeError, IndexError, KeyError, TypeError):
        return None

    metadata = {
        _clean_description(entry.get("label")).casefold(): _clean_description(entry.get("value"))
        for entry in manifest.get("metadata") or []
        if isinstance(entry, dict)
    }
    image_rights = image.get("rights") or canvas.get("rights")
    # Manifest-level rights can describe the JSON itself. Yale records the
    # work's rights separately in the Copyright Statement field.
    if not image_rights and metadata.get("copyright statement", "").casefold() != "public domain":
        return None
    rights = _clean_url(image_rights or manifest.get("rights"))
    license_name = {
        "https://creativecommons.org/publicdomain/zero/1.0": "CC0",
        "https://creativecommons.org/publicdomain/mark/1.0": "Public domain",
    }.get(rights.rstrip("/"))
    image_url = _clean_url(image.get("id"))
    if not license_name or not image_url.startswith(YALE_IMAGE_BASE):
        return None

    # Yale publishes an Image API 2 service inside its Presentation API 3 manifests.
    service = image.get("service") or {}
    if isinstance(service, list):
        service = service[0]
    thumb_url = image_url
    if isinstance(service, dict):
        image_base = _clean_url(service.get("id") or service.get("@id"))
        if image_base.startswith(YALE_IMAGE_BASE):
            thumb_url = f"{image_base.rstrip('/')}/full/!1024,1024/0/default.jpg"
    return {
        "source": "yale", "source_id": f"{museum}:{object_id}",
        "title": metadata.get("title") or _clean_description(manifest.get("label")) or "Untitled",
        "artist": metadata.get("creator") or metadata.get("artist", ""),
        "date": metadata.get("date", ""),
        "medium": metadata.get("medium", ""),
        "description": _clean_description(manifest.get("summary") or metadata.get("description")),
        "search_text": {"Yale catalogue": metadata, "Wikidata": index_text},
        "license": license_name,
        "attribution": _clean_description((manifest.get("requiredStatement") or {}).get("value")),
        "page_url": YALE_OBJECT_URLS[museum].format(object_id),
        "image_url": image_url, "thumb_url": thumb_url,
        "width": _as_int(image.get("width") or canvas.get("width")),
        "height": _as_int(image.get("height") or canvas.get("height")),
        "coverage_note": "Yale IIIF images found through Wikidata (partial collection)",
    }


def _search_yale_iiif(query: str, need: int) -> list[dict]:
    """Find Yale object IDs in Wikidata and verify images with the owning museum."""
    import sources
    words = re.findall(r"[^\W_]+", query)
    if not words:
        return []

    def wikidata(params):
        url = WIKIDATA_API_URL + "?" + urllib.parse.urlencode({**params, "format": "json"})
        return sources._get_json(url, "yale_wikidata", headers=YALE_DATA_HEADERS,
                                 required=True, timeout=10, attempts=1)

    properties = "|".join(YALE_WIKIDATA_MUSEUMS)
    search = wikidata({
        "action": "query", "list": "search", "srnamespace": 0, "srprop": "",
        "srlimit": min(50, max(12, need * 3)),
        "srsearch": " ".join([*words, f"haswbstatement:{properties}"]),
    })
    ids = [
        hit["title"] for hit in (search.get("query") or {}).get("search", [])
        if re.fullmatch(r"Q[1-9][0-9]*", hit.get("title", ""))
    ]
    if not ids:
        return []
    entities = wikidata({
        "action": "wbgetentities", "ids": "|".join(ids), "languages": "en",
        "props": "claims|labels|descriptions|aliases",
    }).get("entities") or {}
    objects = {}
    for entity_id in ids:
        entity = entities.get(entity_id) or {}
        claims = entity.get("claims") or {}
        index_text = [
            ((entity.get(field) or {}).get("en") or {}).get("value", "")
            for field in ("labels", "descriptions")
        ]
        aliases = (entity.get("aliases") or {}).get("en", [])
        index_text.extend(alias.get("value", "") for alias in aliases)
        for property_id, museum in YALE_WIKIDATA_MUSEUMS.items():
            for claim in claims.get(property_id, []):
                value = ((claim.get("mainsnak") or {}).get("datavalue") or {}).get("value")
                if (claim.get("rank") != "deprecated" and isinstance(value, str)
                        and re.fullmatch(r"[1-9][0-9]*", value)):
                    objects.setdefault((museum, value), index_text)

    def fetch(entry):
        (museum, object_id), index_text = entry
        url = YALE_MANIFEST_URL.format(museum=museum, object_id=object_id)
        try:
            manifest = sources._get_json(url, "yale_iiif", headers=YALE_DATA_HEADERS,
                                         required=True, timeout=8, attempts=1)
        except sources.CollectionRequestError as exc:
            return None, exc if exc.status != 404 else None
        return _parse_yale_manifest(manifest, museum, object_id, index_text), None

    results = []
    failure = None
    remaining = iter(objects.items())
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        while group := list(islice(remaining, min(4, need - len(results)))):
            access_error = None
            for item, error in map_work(pool, fetch, group):
                if item:
                    results.append(item)
                if error and error.status in (202, 401, 403, 429):
                    access_error = error
                failure = failure or error
            if access_error:
                failure = access_error
                break
    if not results and failure:
        raise failure
    return results


def parse_mia_response(data: dict, need: int) -> list[dict]:
    """Keep only Mia public-domain works with a valid public image."""
    out = []
    hits = ((data or {}).get("hits") or {}).get("hits") or []
    for hit in hits:
        try:
            record = hit.get("_source") or {}
            if (record.get("rights_type") != "Public Domain"
                    or record.get("image") != "valid"
                    or _as_int(record.get("public_access")) != 1):
                continue
            source_id = str(record.get("id") or hit.get("_id") or "")
            if not source_id:
                continue
            cache_location = str(record.get("Cache_Location") or "").strip()
            rendition = str(record.get("Primary_RenditionNumber") or "").strip()
            if not cache_location or not rendition:
                continue
            cache_path = "/".join(
                urllib.parse.quote(part, safe="")
                for part in cache_location.replace("\\", "/").split("/")
                if part and part not in (".", "..")
            )
            rendition_base = re.sub(r"\.jpg$", "", rendition, flags=re.IGNORECASE)
            rendition_base = urllib.parse.quote(rendition_base, safe="")
            if not cache_path or not rendition_base:
                continue
            image_base = f"{MIA_IMAGE_CDN_URL}/{cache_path}/{rendition_base}"
            image_url = f"{image_base}_full.jpg"
            thumb_url = f"{image_base}_800.jpg"
            out.append({
                "source": "mia", "source_id": source_id,
                "title": str(record.get("title") or "Untitled"),
                "artist": str(record.get("artist") or ""),
                "date": str(record.get("dated") or ""),
                "medium": str(record.get("medium") or record.get("classification") or ""),
                "description": str(record.get("text") or ""),
                "search_text": {
                    "Description": record.get("text"),
                    "Classification": record.get("classification"),
                    "Culture": record.get("culture"),
                    "Country": record.get("country"),
                    "Style": record.get("style"),
                    "Tags": record.get("tags"),
                    "Credit line": record.get("creditline"),
                },
                "license": "Public Domain",
                "page_url": f"https://collections.artsmia.org/art/{source_id}",
                "image_url": image_url, "thumb_url": thumb_url,
                "width": _as_int(record.get("image_width")),
                "height": _as_int(record.get("image_height")),
                "preview_width": 800,
                "requires_source_visit": True,
            })
        except (KeyError, TypeError, ValueError):
            continue
        if len(out) >= need * 2:
            break
    return out


def mia(query: str, need: int, cue=None) -> list[dict]:
    import sources
    encoded = urllib.parse.quote(query, safe="")
    url = f"{MIA_SEARCH_URL}/{encoded}?size={min(max(need * 5, 50), 200)}"
    return parse_mia_response(sources._get_json(url, "mia") or {}, need)


def _paris_musees_key() -> str:
    configured = (os.environ.get("PARIS_MUSEES_API_TOKEN", "").strip()
                  or os.environ.get("PARIS_MUSEES_API_KEY", "").strip())
    if configured:
        return configured
    try:
        import keys
        return str(keys.get_key("paris_musees")
                   or keys.get_key("paris") or "").strip()
    except (ImportError, OSError):
        return ""


def _post_json_cached(url: str, payload: dict, headers: dict, source: str) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    digest = hashlib.sha1(url.encode("utf-8") + body).hexdigest()[:20]
    data_dir = Path(os.environ.get("SEARCH_DATA_DIR") or Path(__file__).resolve().parent / "data")
    cache_dir = data_dir / "api-cache"
    cache_path = cache_dir / f"{source}_{digest}.json"
    try:
        with cache_path.open() as stream:
            return json.load(stream)
    except (OSError, ValueError):
        pass
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={
            "User-Agent": "GnosisInteractiveImageSearch/1.0",
            "Content-Type": "application/json", **headers,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=network_timeout(45)) as response:
            data = json.loads(response.read().decode("utf-8"))
        if not data.get("errors"):
            cache_dir.mkdir(parents=True, exist_ok=True)
            with cache_path.open("w") as stream:
                json.dump(data, stream)
        return data
    except (OSError, ValueError, urllib.error.HTTPError):
        return {}


def _drupal_original_image(value: str) -> str:
    """Turn a Drupal styled derivative into its public original URL."""
    url = _clean_url(value)
    parsed = urllib.parse.urlsplit(url)
    path = re.sub(r"/styles/[^/]+/public/", "/", parsed.path, count=1)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def parse_paris_musees_response(data: dict, need: int) -> list[dict]:
    out = []
    entities = (((data or {}).get("data") or {}).get("nodeQuery") or {}).get("entities") or []
    for record in entities:
        try:
            visual = next((value.get("entity") or {}
                           for value in record.get("fieldVisuelsPrincipals") or []
                           if (value.get("entity") or {}).get("vignette")), {})
            thumb_url = _clean_url(visual.get("vignette") or "")
            if not thumb_url:
                continue
            source_id = str(record.get("entityId") or record.get("entityUuid") or "")
            date = record.get("fieldDateProduction") or {}
            date_text = date.get("sort") if isinstance(date, dict) else date
            artist = _first_entity_name(record.get("fieldOeuvreAuteurs") or [])
            medium = _first_entity_name(record.get("fieldMateriauxTechnique") or [])
            out.append({
                "source": "paris_musees", "source_id": source_id,
                "title": str(record.get("title") or "Untitled"),
                "artist": artist, "date": str(date_text or ""),
                "medium": medium, "license": "CC0",
                "page_url": _clean_url(record.get("absolutePath") or ""),
                "image_url": _drupal_original_image(thumb_url),
                "thumb_url": thumb_url, "width": 0, "height": 0,
            })
        except (KeyError, TypeError, ValueError):
            continue
        if len(out) >= need * 2:
            break
    return out


def paris_musees(query: str, need: int, cue=None) -> list[dict]:
    token = _paris_musees_key()
    if not token:
        return []
    # The public API exposes only copyright-free visuals.  LIKE provides the
    # broad title/author/subject behavior expected by the unified search UI.
    safe_query = query.replace("\\", "\\\\").replace('"', '\\"')
    limit = min(max(need * 3, 30), 100)
    graphql = f'''{{
      nodeQuery(limit: {limit}, filter: {{conditions: [
        {{field: "type", value: "oeuvre"}},
        {{field: "title", value: "{safe_query}", operator: LIKE}}
      ]}}) {{
        entities {{ entityId entityUuid
          ... on NodeOeuvre {{
            title absolutePath
            fieldVisuelsPrincipals {{ entity {{ vignette }} }}
            fieldOeuvreAuteurs {{ entity {{ name }} }}
            fieldDateProduction {{ sort }}
            fieldMateriauxTechnique {{ entity {{ name }} }}
          }}
        }}
      }}
    }}'''
    data = _post_json_cached(
        PARIS_MUSEES_GRAPHQL_URL, {"query": graphql},
        {"auth-token": token}, "paris_musees",
    )
    items = parse_paris_musees_response(data, need)

    def fetch_description(item):
        try:
            document = _universal_comasonry_fetch_text(item.get("page_url") or "")
            return parse_paris_musees_detail_page(document)
        except (OSError, ValueError):
            return ""

    count = min(need, len(items))
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, count or 1)) as pool:
        descriptions = [future.result() for future in [submit(pool, fetch_description, value) for value in items[:count]]]
    for item, description in zip(items, descriptions):
        item["description"] = description
    return items


class NGACatalog:
    """Compact FTS index built from the NGA's official open-data release."""

    def __init__(self, database_path: str | Path):
        self.database_path = Path(database_path)
        self._refresh_lock = threading.Lock()
        self._started = False

    def start(self):
        if not self._started:
            self._started = True
            threading.Thread(target=self.refresh_if_needed, daemon=True).start()

    def _is_fresh(self) -> bool:
        try:
            if time.time() - self.database_path.stat().st_mtime >= NGA_REFRESH_SECONDS:
                return False
            with sqlite3.connect(self.database_path) as connection:
                connection.execute("SELECT 1 FROM works LIMIT 1").fetchone()
            return True
        except (OSError, sqlite3.Error):
            return False

    def refresh_if_needed(self):
        if self._is_fresh() or not self._refresh_lock.acquire(blocking=False):
            return
        archive_path = None
        try:
            self.database_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                prefix="nga-open-data-", suffix=".zip",
                dir=self.database_path.parent, delete=False,
            ) as archive:
                archive_path = Path(archive.name)
                request = urllib.request.Request(
                    NGA_ARCHIVE_URL,
                    headers={"User-Agent": "GnosisInteractiveImageSearch/1.0"},
                )
                with urllib.request.urlopen(request, timeout=network_timeout(120)) as response:
                    while chunk := response.read(1024 * 1024):
                        archive.write(chunk)
            self.build_from_archive(archive_path)
        except Exception as exc:
            print(f"NGA catalog refresh failed: {type(exc).__name__}: {exc}")
        finally:
            if archive_path:
                archive_path.unlink(missing_ok=True)
            self._refresh_lock.release()

    @staticmethod
    def _archive_member(archive: zipfile.ZipFile, suffix: str) -> str:
        return next(name for name in archive.namelist() if name.endswith(suffix))

    def build_from_archive(self, archive_path: str | Path):
        temp_path = self.database_path.with_suffix(".db.tmp")
        temp_path.unlink(missing_ok=True)
        images = {}
        with zipfile.ZipFile(archive_path) as archive:
            with archive.open(self._archive_member(archive, NGA_IMAGES_SUFFIX)) as raw:
                reader = csv.DictReader(io.TextIOWrapper(
                    raw, encoding="utf-8-sig", newline=""
                ))
                for row in reader:
                    object_id = str(row.get("depictstmsobjectid") or "")
                    if (not object_id or row.get("openaccess") != "1"
                            or not row.get("iiifurl")):
                        continue
                    current = images.get(object_id)
                    priority = (
                        0 if str(row.get("viewtype") or "").lower() == "primary" else 1,
                        _as_int(row.get("sequence")),
                    )
                    if current is None or priority < current[0]:
                        images[object_id] = (priority, row)

            connection = sqlite3.connect(temp_path)
            try:
                connection.executescript("""
                    PRAGMA journal_mode=OFF;
                    PRAGMA synchronous=OFF;
                    CREATE TABLE works (
                        objectid TEXT PRIMARY KEY,
                        title TEXT, artist TEXT, displaydate TEXT, medium TEXT,
                        classification TEXT, description TEXT, iiifurl TEXT,
                        thumburl TEXT, width INTEGER, height INTEGER
                    );
                    CREATE VIRTUAL TABLE works_fts USING fts5(
                        objectid UNINDEXED, title, artist, displaydate, medium,
                        classification, description,
                        content='works', content_rowid='rowid',
                        tokenize='unicode61 remove_diacritics 2'
                    );
                """)
                rows = []
                with archive.open(self._archive_member(archive, NGA_OBJECTS_SUFFIX)) as raw:
                    reader = csv.DictReader(io.TextIOWrapper(
                        raw, encoding="utf-8-sig", newline=""
                    ))
                    for obj in reader:
                        object_id = str(obj.get("objectid") or "")
                        image_entry = images.get(object_id)
                        if not image_entry:
                            continue
                        image = image_entry[1]
                        rows.append((
                            object_id, str(obj.get("title") or "Untitled"),
                            str(obj.get("attribution") or ""),
                            str(obj.get("displaydate") or ""),
                            str(obj.get("medium") or ""),
                            str(obj.get("classification") or ""),
                            str(image.get("assistivetext") or ""),
                            str(image.get("iiifurl") or ""),
                            str(image.get("iiifthumburl") or ""),
                            _as_int(image.get("width")), _as_int(image.get("height")),
                        ))
                        if len(rows) >= 1000:
                            self._insert_rows(connection, rows)
                            rows.clear()
                self._insert_rows(connection, rows)
                connection.commit()
                connection.execute("INSERT INTO works_fts(works_fts) VALUES('rebuild')")
                connection.execute("INSERT INTO works_fts(works_fts) VALUES('optimize')")
                connection.commit()
            finally:
                connection.close()
        temp_path.replace(self.database_path)

    @staticmethod
    def _insert_rows(connection: sqlite3.Connection, rows: list[tuple]):
        if rows:
            connection.executemany("INSERT INTO works VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)

    @staticmethod
    def _fts_query(query: str) -> str:
        terms = NGACatalog._query_terms(query)
        aliases = NGA_COMPOUND_CONCEPTS.get(terms, ())
        if aliases:
            phrase = " ".join(terms)
            alternatives = [f'"{alias}"*' for alias in aliases]
            alternatives.append(f'"{phrase}"')
            return " OR ".join(alternatives)
        if len(terms) == 1:
            # Preserve useful partial matching for a single distinctive term.
            return f'"{terms[0]}"*'
        # Prefixes make common multiword searches explode (rose/rosette,
        # cross/crossed/cross-hatching). Multiword retrieval uses whole tokens.
        return " AND ".join(f'"{term}"' for term in terms)

    @staticmethod
    def _query_terms(query: str) -> tuple[str, ...]:
        normalized = unicodedata.normalize("NFKC", str(query or "")).casefold()
        return tuple(
            term for term in re.findall(r"[\w]+", normalized, flags=re.UNICODE)
            if len(term) > 1
        )

    @staticmethod
    def _field_tokens(value: str) -> tuple[str, ...]:
        normalized = unicodedata.normalize("NFKC", str(value or "")).casefold()
        return tuple(re.findall(r"[\w]+", normalized, flags=re.UNICODE))

    @staticmethod
    def _contains_phrase(tokens: tuple[str, ...], phrase: tuple[str, ...]) -> bool:
        return any(
            tokens[index:index + len(phrase)] == phrase
            for index in range(len(tokens) - len(phrase) + 1)
        )

    @staticmethod
    def _terms_are_close(tokens: tuple[str, ...], terms: tuple[str, ...],
                         window: int = 12) -> bool:
        """Require all query concepts to occur in one compact metadata field."""
        positions = {
            term: [index for index, token in enumerate(tokens) if token == term]
            for term in terms
        }
        if any(not indexes for indexes in positions.values()):
            return False
        return any(
            all(any(abs(other - anchor) <= window for other in positions[term])
                for term in terms)
            for anchor in positions[terms[0]]
        )

    @classmethod
    def _matches_focus_policy(cls, row: sqlite3.Row,
                              terms: tuple[str, ...]) -> bool:
        if len(terms) <= 1:
            return True
        # A multiword query must be supported coherently by one meaningful
        # field. Medium, date, and classification may rank a hit but cannot
        # manufacture one by supplying a stray term from another field.
        strong_fields = tuple(
            cls._field_tokens(row[field])
            for field in ("title", "artist", "description")
        )
        aliases = NGA_COMPOUND_CONCEPTS.get(terms, ())
        if aliases:
            return any(
                cls._contains_phrase(tokens, terms)
                or any(any(token.startswith(alias) for token in tokens)
                       for alias in aliases)
                for tokens in strong_fields
            )
        return any(cls._terms_are_close(tokens, terms) for tokens in strong_fields)

    def search(self, query: str, need: int, cue=None) -> list[dict]:
        if not self.database_path.exists():
            self.start()
            raise RuntimeError("NGA catalog is preparing its first local index")
        expression = self._fts_query(query)
        if not expression:
            return []
        terms = self._query_terms(query)
        target = max(need * 2, 20)
        # Focus filtering happens after FTS retrieval. Scan beyond the display
        # target so rejected lexical coincidences do not hide later good hits.
        scan_limit = min(max(target * 20, 400), 5000)
        with sqlite3.connect(self.database_path) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute("""
                SELECT works.* FROM works_fts
                JOIN works ON works.rowid = works_fts.rowid
                WHERE works_fts MATCH ?
                ORDER BY bm25(works_fts, 0.0, 8.0, 2.0, 0.1, 0.25, 0.5, 3.0)
                LIMIT ?
            """, (expression, scan_limit)).fetchall()
        out = []
        for row in rows:
            if not self._matches_focus_policy(row, terms):
                continue
            iiif = str(row["iiifurl"] or "").rstrip("/")
            title = str(row["title"] or "Untitled")
            out.append({
                "source": "nga", "source_id": str(row["objectid"]),
                "title": title,
                "artist": str(row["artist"] or ""),
                "date": str(row["displaydate"] or ""),
                "medium": "; ".join(filter(None, (
                    str(row["classification"] or ""), str(row["medium"] or "")
                ))),
                "license": "NGA Open Access",
                "page_url": _nga_artwork_url(str(row["objectid"]), title),
                "image_url": f"{iiif}/full/full/0/default.jpg",
                # NGA's published iiifthumburl is only 200 px wide. That is
                # visibly soft in our 520 px tiles (and worse on HiDPI
                # displays), so request a bounded preview from the same IIIF
                # service instead of upscaling the catalog thumbnail.
                "thumb_url": f"{iiif}/full/!1024,1024/0/default.jpg",
                "width": _as_int(row["width"]), "height": _as_int(row["height"]),
                "description": str(row["description"] or ""),
            })
            if len(out) >= target:
                break
        return out
