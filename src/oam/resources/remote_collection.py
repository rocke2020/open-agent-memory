"""Bounded public web/site and pinned GitHub snapshot acquisition."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import posixpath
import time
from dataclasses import dataclass
from html import escape
from html.parser import HTMLParser
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from xml.etree.ElementTree import tostring

from defusedxml import ElementTree as ET

from oam.resources.collections import ArchiveLimits, collection_url_identity, prepare_archive
from oam.resources.remote_collection_fetch import fetch_public
from oam.resources.remote_collection_robots import RobotsPolicies
from oam.resources.url_fetch import require_public_file_url, safe_source_url


@dataclass(frozen=True)
class RemoteChild:
    key: str
    content: bytes
    filename: str
    media_type: str
    provenance: dict


class RemoteCollectionLimit(ValueError):
    """The bounded import has retained only a partial discovery."""


class RemoteDiscovery(list[RemoteChild]):
    limited: bool = False
    reason: str = ""

    def __init__(self):
        super().__init__()
        self.failures: list[dict[str, str]] = []

    def mark_limited(self, reason: str):
        self.limited = True
        self.reason = reason


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.discovery = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "a" and attributes.get("href"):
            self.links.append(attributes["href"])
        if tag == "link" and attributes.get("href") and attributes.get("rel") == "alternate":
            self.discovery.append(attributes["href"])


def validate_remote_options(options: dict | None) -> None:
    options = {} if options is None else options
    keys = {
        "max_pages",
        "max_depth",
        "max_total_bytes",
        "max_requests",
        "approved_origins",
        "path_prefix",
        "include_paths",
        "exclude_paths",
        "download_linked_files",
        "ref",
    }
    if not isinstance(options, dict) or set(options) - keys:
        raise ValueError("unknown or malformed remote options")
    for key in ("max_pages", "max_depth", "max_total_bytes", "max_requests"):
        if key in options and type(options[key]) is not int:
            raise ValueError("remote numeric options require integer values")
    for key in ("include_paths", "exclude_paths", "approved_origins"):
        if key in options and (
            not isinstance(options[key], list)
            or len(options[key]) > 100
            or any(not isinstance(value, str) for value in options[key])
        ):
            raise ValueError("remote list options require bounded string lists")
    for key in ("path_prefix", "ref"):
        if key in options and not isinstance(options[key], str):
            raise ValueError("remote string option is invalid")
    if "download_linked_files" in options and type(options["download_linked_files"]) is not bool:
        raise ValueError("download_linked_files requires a boolean")
    for value in (
        options.get("include_paths", [])
        + options.get("exclude_paths", [])
        + ([options["path_prefix"]] if options.get("path_prefix") else [])
    ):
        if (
            not value.startswith("/")
            or "?" in value
            or "#" in value
            or ".." in unquote(value).split("/")
        ):
            raise ValueError("path prefixes require absolute URL paths")
    for origin in options.get("approved_origins", []):
        collection_url_identity(origin)
    for key, minimum, maximum in (
        ("max_pages", 1, 1000),
        ("max_depth", 0, 10),
        ("max_total_bytes", 1, None),
        ("max_requests", 1, 4000),
    ):
        if key in options and (
            options[key] < minimum or (maximum is not None and options[key] > maximum)
        ):
            raise ValueError("invalid remote collection limits")


def validate_remote_source(url: str) -> None:
    require_public_file_url(url)


def discover_remote(
    url: str, mode: str, options: dict | None = None, limits=None, *, fetch=None
) -> RemoteDiscovery:
    validate_remote_options(options)
    options = {} if options is None else options
    max_pages = int(options.get("max_pages", 50))
    max_depth = int(options.get("max_depth", 1))
    max_bytes = getattr(limits, "max_bytes", 16 * 1024 * 1024)
    max_total = min(max_bytes, int(options.get("max_total_bytes", max_bytes)))
    max_requests = min(max_pages * 4, int(options.get("max_requests", max_pages * 4)))
    deadline = time.monotonic() + getattr(limits, "url_fetch_timeout_seconds", 30)
    if not 1 <= max_pages <= 1000 or not 0 <= max_depth <= 10 or max_total < 1 or max_requests < 1:
        raise ValueError("invalid remote collection limits")
    requested_mode = mode
    base = collection_url_identity(url)
    if mode == "auto":
        parsed_auto = urlsplit(base)
        path_parts = parsed_auto.path.strip("/").split("/")
        if (
            parsed_auto.hostname in {"github.com", "bitbucket.org"}
            and len(path_parts) == 2
            or (
                parsed_auto.hostname == "gitlab.com"
                and len(path_parts) >= 2
                and "/-/" not in parsed_auto.path
            )
        ):
            mode = "git"
        elif parsed_auto.path.lower().endswith(
            (".rss", ".atom", "sitemap.xml", "feed.xml", "rss.xml", "atom.xml")
        ):
            mode = "site"
        else:
            mode = "web"
    raw_parts = urlsplit(base)
    raw_path = None
    if raw_parts.hostname == "github.com" and "/blob/" in raw_parts.path:
        pieces = raw_parts.path.strip("/").split("/")
        base = "https://raw.githubusercontent.com/" + "/".join(pieces[:2] + pieces[3:])
        raw_path = "/".join(pieces[4:])
    elif raw_parts.hostname == "raw.githubusercontent.com":
        raw_path = "/".join(raw_parts.path.strip("/").split("/")[3:])

    if raw_path and requested_mode == "auto":
        mode = "web"

    def origin(value):
        return urlsplit(value).scheme, urlsplit(value).netloc

    allowed = {origin(base)} | {
        origin(collection_url_identity(x)) for x in options.get("approved_origins", [])
    }
    includes = options.get("include_paths", []) or (
        [options["path_prefix"]] if options.get("path_prefix") else []
    )
    excludes = options.get("exclude_paths", [])

    def path_allowed(value):
        path = posixpath.normpath(unquote(urlsplit(value).path))

        def matches(prefix):
            prefix = posixpath.normpath(unquote(prefix))
            return prefix == "/" or path == prefix or path.startswith(prefix.rstrip("/") + "/")

        return (not includes or any(matches(p) for p in includes)) and not any(
            matches(p) for p in excludes
        )

    total = 0
    requests = 0

    def read_body(target, hops=0):
        nonlocal total, requests
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RemoteCollectionLimit("remote collection time limit exceeded")
        if requests >= max_requests:
            raise RemoteCollectionLimit("remote collection request limit exceeded")
        if total >= max_total:
            raise RemoteCollectionLimit("remote collection byte limit exceeded")
        requests += 1
        if fetch is None:
            body, media = fetch_public(
                target,
                max_bytes=max_total - total,
                timeout_seconds=remaining,
                approved_origins=options.get("approved_origins", []),
                follow_redirects=False,
            )
        else:
            body, media = fetch(target)
        if media == "application/x-oam-redirect":
            redirected = collection_url_identity(body.decode())
            if (
                hops >= 5
                or origin(redirected) not in allowed
                or (urlsplit(target).path != "/robots.txt" and not path_allowed(redirected))
            ):
                raise ValueError("redirect escaped collection origin/path policy")
            if (
                urlsplit(target).path != "/robots.txt"
                and mode != "git"
                and not robots.allowed(redirected)
            ):
                raise ValueError("redirect destination is disallowed by robots policy")
            return read_body(redirected, hops + 1)
        total += len(body)
        if len(body) > max_bytes or total > max_total:
            raise RemoteCollectionLimit("remote collection byte limit exceeded")
        if time.monotonic() > deadline:
            raise RemoteCollectionLimit("remote collection time limit exceeded")
        return body, media

    robots = RobotsPolicies(read_body)

    def read(target):
        if mode != "git" and not robots.allowed(target):
            raise ValueError("remote page is disallowed by robots policy")
        return read_body(target)

    def candidate(parent, raw):
        parts = urlsplit(urljoin(parent, raw))
        if parts.scheme != "https":
            return None
        target = collection_url_identity(
            urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
        )
        if origin(target) not in allowed or not path_allowed(target):
            return None
        return target

    def child(target, body, media):
        path = urlsplit(target).path
        filename = path.rsplit("/", 1)[-1] or "index.html"
        return RemoteChild(
            hashlib.sha256(target.encode()).hexdigest(),
            body,
            filename,
            media,
            {"source_url": safe_source_url(target), **({"path": raw_path} if raw_path else {})},
        )

    results = RemoteDiscovery()
    if mode == "git":
        try:
            results.extend(_git_snapshot(base, options, read, max_pages, max_total, max_bytes))
        except RemoteCollectionLimit as exc:
            results.mark_limited(str(exc))
        return results
    if mode not in {"auto", "web", "crawl", "site"}:
        raise ValueError("unsupported remote mode")

    class Frontier(list):
        def append(self, item):
            if len(self) >= max_requests:
                results.mark_limited("remote collection frontier limit reached")
            else:
                super().append(item)

    queue = Frontier([(base, 0)])
    optional_targets = set()
    seen = set()
    while queue and len(results) < max_pages:
        target, depth = queue.pop(0)
        if target in seen:
            continue
        seen.add(target)
        if len(seen) > max_pages * 4:
            results.mark_limited("remote discovery request limit exceeded")
            break
        try:
            body, media = read(target)
        except RemoteCollectionLimit as exc:
            results.mark_limited(str(exc))
            break
        except Exception as exc:
            if target in optional_targets:
                continue
            if depth == 0:
                raise
            results.mark_limited("one or more discovered members failed")
            results.failures.append(
                {
                    "key": hashlib.sha256(target.encode()).hexdigest(),
                    "source_url": safe_source_url(target),
                    "reason": "fetch_unavailable"
                    if isinstance(exc, (RuntimeError, OSError))
                    else "source_rejected",
                }
            )
            continue
        if mode == "site" and urlsplit(target).path == "/robots.txt":
            for line in body.decode("utf-8", errors="replace").splitlines():
                if line.lower().startswith("sitemap:"):
                    selected = candidate(target, line.split(":", 1)[1].strip())
                    if selected:
                        queue.append((selected, depth + 1))
            continue
        if mode == "site":
            try:
                root = ET.fromstring(body, forbid_dtd=True)
            except ET.ParseError:
                root = None
            kind = root.tag.rsplit("}", 1)[-1] if root is not None else ""
            if root is None:
                kind = ""
            if root is not None and kind in {"rss", "feed"}:
                entries = [e for e in root.iter() if e.tag.rsplit("}", 1)[-1] in {"item", "entry"}]
                for entry_number, entry in enumerate(entries, 1):
                    if len(results) >= max_pages:
                        results.mark_limited("remote collection page limit reached")
                        break
                    fields = {e.tag.rsplit("}", 1)[-1]: e for e in entry}
                    identifier = (
                        "".join(fields["guid"].itertext())
                        if "guid" in fields
                        else "".join(fields["id"].itertext())
                        if "id" in fields
                        else ""
                    )
                    link = fields.get("link")
                    href = (link.get("href") or link.text) if link is not None else None
                    selected = candidate(target, href) if href else target
                    if not selected:
                        continue
                    inline = next(
                        (
                            fields[name]
                            for name in ("encoded", "content", "description", "summary")
                            if name in fields
                        ),
                        None,
                    )
                    if inline is not None:
                        text = (inline.text or "") + "".join(
                            tostring(element, encoding="unicode") for element in inline
                        )
                        text = text.strip()
                        if text:
                            title = "".join(fields["title"].itertext()) if "title" in fields else ""
                            encoded = (
                                "<article><h1>" + escape(title) + "</h1>" + text + "</article>"
                            ).encode("utf-8")
                            if len(encoded) > max_bytes:
                                raise ValueError("feed entry exceeds byte limit")
                            key = hashlib.sha256(
                                (
                                    target
                                    + "#"
                                    + (identifier or selected + ":" + str(entry_number))
                                ).encode()
                            ).hexdigest()
                            results.append(
                                RemoteChild(
                                    key,
                                    encoded,
                                    "feed-entry.html",
                                    "text/html",
                                    {
                                        "source_url": safe_source_url(selected),
                                        "feed_url": safe_source_url(target),
                                        "feed_entry_id": safe_source_url(identifier)
                                        if identifier.startswith("https://")
                                        else identifier,
                                    },
                                )
                            )
                            continue
                    if href:
                        queue.append((selected, depth + 1))
                continue
            if root is not None and kind in {"sitemapindex", "urlset"}:
                links = []
                for element in root.iter():
                    tag = element.tag.rsplit("}", 1)[-1]
                    if tag == "loc" and element.text:
                        links.append(element.text.strip())
                    elif tag == "link":
                        href = element.get("href") or element.text
                        if href and element.get("rel", "alternate") == "alternate":
                            links.append(href.strip())
                if len(links) > max_pages * 4:
                    results.mark_limited("remote discovery link limit reached")
                for raw in links[: max_pages * 4]:
                    selected = candidate(target, raw)
                    if selected:
                        queue.append((selected, depth + 1))
                continue
        results.append(child(target, body, media))
        if media == "text/html" and (
            (mode == "crawl" and depth < max_depth) or (mode == "site" and depth == 0)
        ):
            parser = _Links()
            parser.feed(body.decode("utf-8", errors="replace"))
            links = parser.links if mode == "crawl" else parser.discovery
            if mode == "site":
                for conventional in (
                    "/robots.txt",
                    "/sitemap.xml",
                    "/feed.xml",
                    "/rss.xml",
                    "/atom.xml",
                ):
                    selected = candidate(target, conventional)
                    if selected:
                        optional_targets.add(selected)
                        queue.append((selected, depth + 1))
            if len(links) > max_pages * 4:
                results.mark_limited("remote discovery link limit reached")
            for raw in links[: max_pages * 4]:
                selected = candidate(target, raw)
                if not selected:
                    continue
                linked = urlsplit(selected)
                suffix = linked.path.rsplit("/", 1)[-1].rsplit(".", 1)
                is_file = len(suffix) == 2 and suffix[-1].lower() not in {
                    "html",
                    "htm",
                    "php",
                    "asp",
                    "aspx",
                }
                if (
                    mode == "crawl"
                    and is_file
                    and (
                        not options.get("download_linked_files", False)
                        or origin(selected) != origin(base)
                    )
                ):
                    continue
                queue.append((selected, depth + 1))
    if queue and len(results) >= max_pages:
        results.mark_limited("remote collection page limit reached")
    return results


def _git_snapshot(url, options, read, max_files, max_total, max_bytes):
    parsed = urlsplit(url)
    parts = parsed.path.strip("/").split("/")
    host = parsed.hostname
    ref = options.get("ref", "HEAD")
    if len(parts) < 2 or any(not part or part in {".", ".."} for part in parts):
        raise ValueError("invalid public repository URL")
    parts[-1] = parts[-1].removesuffix(".git")
    project = "/".join(parts)
    if host == "github.com" and len(parts) == 2:
        owner, repo = parts
        api = (
            f"https://api.github.com/repos/{quote(owner, safe='')}/"
            f"{quote(repo, safe='')}/commits/{quote(ref, safe='')}"
        )
        field = "sha"
    elif host == "gitlab.com":
        api = (
            f"https://gitlab.com/api/v4/projects/{quote(project, safe='')}/"
            f"repository/commits/{quote(ref, safe='')}"
        )
        field = "id"
    elif host == "bitbucket.org" and len(parts) == 2:
        api = (
            f"https://api.bitbucket.org/2.0/repositories/{quote(parts[0], safe='')}/"
            f"{quote(parts[1], safe='')}/commit/{quote(ref, safe='')}"
        )
        field = "hash"
    else:
        raise ValueError("unsupported Git transport; upload a bounded repository ZIP snapshot")
    metadata, _ = read(api)
    commit = json.loads(metadata)[field]
    if len(commit) != 40 or any(c not in "0123456789abcdef" for c in commit):
        raise ValueError("Git provider did not resolve an immutable commit")
    if host == "github.com":
        archive_url = f"https://codeload.github.com/{parts[0]}/{parts[1]}/zip/{commit}"
    elif host == "gitlab.com":
        archive_url = (
            f"https://gitlab.com/api/v4/projects/{quote(project, safe='')}/"
            f"repository/archive.zip?sha={commit}"
        )
    else:
        archive_url = f"https://bitbucket.org/{parts[0]}/{parts[1]}/get/{commit}.zip"
    body, _ = read(archive_url)
    members = prepare_archive(body, ArchiveLimits(max_files, max_total, max_bytes))
    from pathspec import GitIgnoreSpec

    ignore_files = []
    for member in members:
        relative = member.key.split("/", 1)[-1]
        if relative.rsplit("/", 1)[-1] == ".gitignore":
            directory = relative.rsplit("/", 1)[0] + "/" if "/" in relative else ""
            spec = GitIgnoreSpec.from_lines(
                member.content.decode("utf-8", errors="replace").splitlines()
            )
            ignore_files.append((directory, spec))
    ignore_files.sort(key=lambda item: len(item[0]))
    result = []
    for member in members:
        path = member.key.split("/", 1)[-1]
        ignored = False
        for directory, spec in ignore_files:
            if path.startswith(directory):
                match = spec.check_file(path[len(directory) :])
                if match.include is not None:
                    ignored = bool(match.include)
        if ignored:
            continue
        if any(part in {".git", "node_modules", "__pycache__"} for part in path.split("/")):
            continue
        if member.content.startswith(b"version https://git-lfs.github.com/spec/v1"):
            continue
        result.append(
            RemoteChild(
                path,
                member.content,
                path.rsplit("/", 1)[-1],
                mimetypes.guess_type(path)[0] or "text/plain",
                {"repository_url": safe_source_url(url), "commit": commit, "path": path},
            )
        )
    return result
