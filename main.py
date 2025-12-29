#!/usr/bin/env python3
import datetime
import hashlib
import json
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

DEFAULT_MAX_ENTRIES = 20
CONTENT_SNIPPET_LIMIT = 1200
USER_AGENT = "LinchMind-ChangelogConnector/0.1"


def now_iso():
    return datetime.datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()


def sha1_text(text):
    return hashlib.sha1(text.encode("utf-8", errors="ignore")).hexdigest()


def strip_html(text):
    text = re.sub(r"<script[\s\S]*?</script>", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def detect_format(url, content_type, body_text):
    if content_type and "xml" in content_type:
        return "rss"
    lower_url = (url or "").lower()
    if lower_url.endswith(".rss") or lower_url.endswith(".atom") or lower_url.endswith(".xml"):
        return "rss"
    if body_text.lstrip().startswith("<?xml"):
        return "rss"
    return "markdown"


def parse_version_and_date(title):
    version_match = re.search(r"v?(\d+(?:\.\d+){0,3})", title)
    date_match = re.search(r"(\d{4}-\d{2}-\d{2})", title)
    version = version_match.group(1) if version_match else None
    date_str = date_match.group(1) if date_match else None
    return version, date_str


def parse_list_field(value):
    if not value:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if not isinstance(value, str):
        return []
    parts = re.split(r"[\s,]+", value.strip())
    return [p for p in parts if p]


def build_sources_from_config(config):
    sources = []
    github_repos = parse_list_field(config.get("github_repos"))
    other_urls = parse_list_field(config.get("urls"))
    url_format = config.get("url_format") or "auto"
    max_entries = config.get("max_entries")

    for repo in github_repos:
        atom_url = to_github_atom_url(repo)
        if not atom_url:
            continue
        sources.append(
            {
                "name": repo,
                "url": atom_url,
                "format": "rss",
                "max_entries": max_entries,
            }
        )

    for url in other_urls:
        sources.append(
            {
                "name": url,
                "url": url,
                "format": url_format,
                "max_entries": max_entries,
            }
        )

    return sources


def build_sources_from_rows(rows):
    sources = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        kind = row.get("kind") or "url"
        if kind == "github":
            repo = row.get("repo") or row.get("url") or ""
            atom_url = to_github_atom_url(repo)
            if not atom_url:
                continue
            sources.append(
                {
                    "name": row.get("name") or repo,
                    "url": atom_url,
                    "format": "rss",
                    "enabled": row.get("enabled", True),
                    "max_entries": row.get("max_entries"),
                }
            )
        else:
            url = row.get("url")
            if not url:
                continue
            sources.append(
                {
                    "name": row.get("name") or url,
                    "url": url,
                    "format": row.get("format") or "auto",
                    "enabled": row.get("enabled", True),
                    "max_entries": row.get("max_entries"),
                }
            )
    return sources


def to_github_atom_url(repo):
    cleaned = repo.strip()
    cleaned = re.sub(r"^https?://github\\.com/", "", cleaned, flags=re.IGNORECASE)
    if not re.match(r"^[^/]+/[^/]+$", cleaned):
        return None
    return f"https://github.com/{cleaned}/releases.atom"


class ConnectorDB:
    def __init__(self, root_dir):
        data_dir = os.path.join(root_dir, "data")
        os.makedirs(data_dir, exist_ok=True)
        db_path = os.path.join(data_dir, "changelog.db")
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self):
        cur = self.conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS source_state (
                url TEXT PRIMARY KEY,
                etag TEXT,
                last_modified TEXT,
                last_checked_at TEXT,
                last_error TEXT
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS raw_items (
                raw_id TEXT PRIMARY KEY,
                url TEXT,
                title TEXT,
                content TEXT,
                content_format TEXT,
                content_hash TEXT,
                metadata TEXT,
                updated_at TEXT
            )
            """
        )
        self.conn.commit()

    def get_source_state(self, url):
        cur = self.conn.cursor()
        cur.execute("SELECT * FROM source_state WHERE url = ?", (url,))
        row = cur.fetchone()
        return dict(row) if row else {}

    def update_source_state(self, url, etag=None, last_modified=None, last_error=None):
        current = self.get_source_state(url)
        if etag is None:
            etag = current.get("etag")
        if last_modified is None:
            last_modified = current.get("last_modified")
        cur = self.conn.cursor()
        cur.execute(
            """
            INSERT INTO source_state (url, etag, last_modified, last_checked_at, last_error)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
                etag=excluded.etag,
                last_modified=excluded.last_modified,
                last_checked_at=excluded.last_checked_at,
                last_error=excluded.last_error
            """,
            (url, etag, last_modified, now_iso(), last_error),
        )
        self.conn.commit()

    def upsert_raw_item(self, raw_id, url, title, content, content_format, metadata):
        content_hash = sha256_text(content)
        cur = self.conn.cursor()
        cur.execute("SELECT content_hash FROM raw_items WHERE raw_id = ?", (raw_id,))
        row = cur.fetchone()
        if row and row[0] == content_hash:
            return False

        cur.execute(
            """
            INSERT INTO raw_items (raw_id, url, title, content, content_format, content_hash, metadata, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(raw_id) DO UPDATE SET
                url=excluded.url,
                title=excluded.title,
                content=excluded.content,
                content_format=excluded.content_format,
                content_hash=excluded.content_hash,
                metadata=excluded.metadata,
                updated_at=excluded.updated_at
            """,
            (
                raw_id,
                url,
                title,
                content,
                content_format,
                content_hash,
                json.dumps(metadata, ensure_ascii=False),
                now_iso(),
            ),
        )
        self.conn.commit()
        return True

    def get_raw_item(self, raw_id):
        cur = self.conn.cursor()
        cur.execute("SELECT * FROM raw_items WHERE raw_id = ?", (raw_id,))
        row = cur.fetchone()
        if not row:
            return None
        metadata = {}
        if row[6]:
            try:
                metadata = json.loads(row[6])
            except json.JSONDecodeError:
                metadata = {}
        return {
            "content": row[3],
            "content_format": row[4],
            "title": row[2],
            "metadata": metadata,
        }


class ChangelogConnector:
    def __init__(self, root_dir):
        self.db = ConnectorDB(root_dir)

    def status(self):
        return "available"

    def collect(self, params):
        config = params.get("config") or {}
        options = params.get("options") or {}
        sources = self._normalize_sources(config)
        max_entries = options.get("limit")
        errors = []
        messages = []

        for source in sources:
            if not source.get("enabled", True):
                continue
            url = source.get("url")
            if not url:
                errors.append("Source missing url")
                continue
            try:
                messages.extend(
                    self._collect_source(url, source, max_entries)
                )
            except Exception as exc:
                errors.append(f"{url}: {exc}")
                self.db.update_source_state(url, last_error=str(exc))

        return {
            "messages": messages,
            "conversations_scanned": len(sources),
            "errors": errors,
        }

    def get_raw(self, params):
        raw_id = params.get("id")
        if not raw_id:
            raise ValueError("Missing raw id")
        raw = self.db.get_raw_item(raw_id)
        if not raw:
            raise ValueError("Raw content not found")
        return {
            "content": raw["content"],
            "content_format": raw["content_format"],
            "title": raw["title"],
            "metadata": raw["metadata"],
        }

    def _normalize_sources(self, sources):
        if not sources:
            return []
        if isinstance(sources, list):
            normalized = []
            for entry in sources:
                if isinstance(entry, str):
                    normalized.append({"url": entry, "format": "auto"})
                elif isinstance(entry, dict):
                    normalized.append(entry)
            return normalized
        if isinstance(sources, dict):
            if isinstance(sources.get("sources"), list):
                return build_sources_from_rows(sources.get("sources"))
            return build_sources_from_config(sources)
        return []

    def _collect_source(self, url, source, max_entries):
        state = self.db.get_source_state(url)
        etag = state.get("etag")
        last_modified = state.get("last_modified")

        content_type, body_text, headers = self._fetch_url(url, etag, last_modified)
        if body_text is None:
            self.db.update_source_state(url, etag=etag, last_modified=last_modified, last_error=None)
            return []

        detected_format = source.get("format", "auto")
        if detected_format == "auto":
            detected_format = detect_format(url, content_type, body_text)

        new_messages = []
        if detected_format == "rss":
            entries = parse_rss_entries(body_text)
            new_messages = self._process_rss_entries(url, entries, source, max_entries)
        else:
            sections = parse_markdown_sections(body_text)
            new_messages = self._process_markdown_sections(url, sections, source, max_entries)

        next_etag = headers.get("ETag") or etag
        next_last_modified = headers.get("Last-Modified") or last_modified
        self.db.update_source_state(
            url,
            etag=next_etag,
            last_modified=next_last_modified,
            last_error=None,
        )
        return new_messages

    def _fetch_url(self, url, etag, last_modified):
        headers = {"User-Agent": USER_AGENT}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=20) as resp:
                content_type = resp.headers.get("Content-Type", "")
                raw = resp.read()
                charset = "utf-8"
                if "charset=" in content_type:
                    charset = content_type.split("charset=")[-1].split(";")[0].strip()
                body_text = raw.decode(charset, errors="replace")
                return content_type, body_text, dict(resp.headers)
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                return None, None, {}
            raise

    def _process_rss_entries(self, source_url, entries, source, max_entries):
        max_entries = max_entries or source.get("max_entries") or DEFAULT_MAX_ENTRIES
        messages = []
        name = source.get("name") or source_url

        for entry in entries[:max_entries]:
            entry_id = entry.get("id") or entry.get("link") or entry.get("title")
            if not entry_id:
                continue
            raw_id = sha1_text(f"{source_url}::{entry_id}")
            title = entry.get("title") or entry_id
            content = entry.get("content") or entry.get("summary") or ""
            content_text = strip_html(content)
            summary = content_text[:CONTENT_SNIPPET_LIMIT]
            version, release_date = parse_version_and_date(title)

            raw_metadata = {
                "url": entry.get("link") or source_url,
                "version": version,
                "release_date": release_date,
                "source_url": source_url,
            }

            updated = self.db.upsert_raw_item(
                raw_id,
                source_url,
                title,
                content,
                "html" if "<" in content else "plain_text",
                raw_metadata,
            )
            if not updated:
                continue

            message_content = f"# {title}\n\n{summary}".strip()
            message_metadata = {
                "raw_id": raw_id,
                "title": title,
                "version": version,
                "release_date": release_date,
                "url": entry.get("link") or source_url,
                "source_uri": entry.get("link") or source_url,
                "item_type": "document",
                "content_format": "markdown",
            }
            messages.append(build_raw_message(raw_id, message_content, name, message_metadata))

        return messages

    def _process_markdown_sections(self, source_url, sections, source, max_entries):
        max_entries = max_entries or source.get("max_entries") or DEFAULT_MAX_ENTRIES
        messages = []
        name = source.get("name") or source_url

        if not sections:
            sections = [{"title": "Changelog", "content": ""}]

        for section in sections[:max_entries]:
            title = section.get("title") or "Changelog"
            content = section.get("content") or ""
            raw_id = sha1_text(f"{source_url}::{title}")
            version, release_date = parse_version_and_date(title)
            raw_metadata = {
                "url": source_url,
                "version": version,
                "release_date": release_date,
                "source_url": source_url,
            }

            updated = self.db.upsert_raw_item(
                raw_id,
                source_url,
                title,
                content,
                "markdown",
                raw_metadata,
            )
            if not updated:
                continue

            summary = content
            if summary:
                summary = summary.strip()
            if summary.startswith("##"):
                summary = "\n".join(summary.splitlines()[1:]).strip()
            if summary and len(summary) > CONTENT_SNIPPET_LIMIT:
                summary = summary[:CONTENT_SNIPPET_LIMIT].rstrip() + "..."
            message_content = f"# {title}\n\n{summary}".strip()
            message_metadata = {
                "raw_id": raw_id,
                "title": title,
                "version": version,
                "release_date": release_date,
                "url": source_url,
                "source_uri": source_url,
                "item_type": "document",
                "content_format": "markdown",
            }
            messages.append(build_raw_message(raw_id, message_content, name, message_metadata))

        return messages


def parse_rss_entries(body_text):
    try:
        root = ET.fromstring(body_text)
    except ET.ParseError:
        return []

    tag = strip_namespace(root.tag)
    if tag == "rss":
        channel = root.find("channel")
        if channel is None:
            for child in root:
                if strip_namespace(child.tag) == "channel":
                    channel = child
                    break
        if channel is None:
            return []
        items = channel.findall("item")
        if not items:
            items = [child for child in channel if strip_namespace(child.tag) == "item"]
        return [parse_rss_item(item) for item in items]
    if tag == "feed":
        return [parse_atom_entry(entry) for entry in root.findall("{http://www.w3.org/2005/Atom}entry")]
    return []


def parse_rss_item(item):
    title = find_text(item, "title")
    link = find_text(item, "link")
    guid = find_text(item, "guid")
    pub_date = find_text(item, "pubDate") or find_text(item, "dc:date")
    content = find_text(item, "content:encoded") or find_text(item, "description")
    return {
        "id": guid or link or title,
        "title": title,
        "link": link,
        "summary": content,
        "content": content,
        "published": pub_date,
    }


def parse_atom_entry(entry):
    title = find_text(entry, "title")
    entry_id = find_text(entry, "id")
    updated = find_text(entry, "updated") or find_text(entry, "published")
    link = None
    for link_el in entry.findall("{http://www.w3.org/2005/Atom}link"):
        if link_el.get("rel") in (None, "alternate"):
            link = link_el.get("href")
            break
    content = find_text(entry, "content") or find_text(entry, "summary")
    return {
        "id": entry_id or link or title,
        "title": title,
        "link": link,
        "summary": content,
        "content": content,
        "published": updated,
    }


def strip_namespace(tag):
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def find_text(parent, tag):
    if ":" in tag:
        prefix, local = tag.split(":", 1)
        if prefix == "content":
            elem = parent.find("{http://purl.org/rss/1.0/modules/content/}%s" % local)
        elif prefix == "dc":
            elem = parent.find("{http://purl.org/dc/elements/1.1/}%s" % local)
        else:
            elem = parent.find(tag)
    else:
        elem = parent.find(tag)
    if elem is None:
        return None
    if elem.text is None:
        return None
    return elem.text.strip()


def parse_markdown_sections(text):
    lines = text.splitlines()
    sections = []
    current_title = None
    current_lines = []

    for line in lines:
        match = re.match(r"^(#{2,3})\s+(.*)", line)
        if match:
            if current_title:
                sections.append({"title": current_title, "content": "\n".join(current_lines).strip()})
            current_title = match.group(2).strip()
            current_lines = [line]
        else:
            if current_title is not None:
                current_lines.append(line)

    if current_title:
        sections.append({"title": current_title, "content": "\n".join(current_lines).strip()})

    return sections


def build_raw_message(raw_id, content, conversation_name, metadata):
    return {
        "source": "changelog",
        "source_id": raw_id,
        "content": content,
        "sender": None,
        "timestamp": None,
        "conversation_type": "unknown",
        "content_type": "text",
        "conversation_name": conversation_name,
        "mentions": [],
        "quoted_content": None,
        "quoted_sender": None,
        "attachments": [],
        "metadata": metadata,
    }


def read_rpc_line():
    line = sys.stdin.readline()
    return line.strip() if line else ""


def write_rpc_response(request_id, result=None, error=None):
    response = {"jsonrpc": "2.0", "id": request_id}
    if error is not None:
        response["error"] = {"code": -32000, "message": str(error)}
    else:
        response["result"] = result
    sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    root_dir = os.environ.get("LINCH_CONNECTOR_ROOT") or os.getcwd()
    connector = ChangelogConnector(root_dir)
    line = read_rpc_line()
    if not line:
        return
    try:
        request = json.loads(line)
    except json.JSONDecodeError as exc:
        write_rpc_response(None, error=f"Invalid JSON: {exc}")
        return

    request_id = request.get("id")
    method = request.get("method")
    params = request.get("params") or {}

    try:
        if method == "status":
            result = connector.status()
        elif method == "collect":
            result = connector.collect(params)
        elif method == "get_raw":
            result = connector.get_raw(params)
        else:
            raise ValueError(f"Unknown method: {method}")
        write_rpc_response(request_id, result=result)
    except Exception as exc:
        write_rpc_response(request_id, error=exc)


if __name__ == "__main__":
    main()
