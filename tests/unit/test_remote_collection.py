from oam.resources.remote_collection import discover_remote as _discover_remote


def discover_remote(*args, **kwargs):
    original = kwargs.get("fetch")
    if original:

        def fetch(url):
            if url.endswith("/robots.txt"):
                try:
                    return original(url)
                except (KeyError, RuntimeError):
                    return b"User-agent: *\nAllow: /", "text/plain"
            return original(url)

        kwargs["fetch"] = fetch
    return _discover_remote(*args, **kwargs)


def test_crawl_preserves_query_identity_and_depth():
    pages = {
        "https://example.com/": (
            b'<html><a href="/?id=1">one</a><a href="/?id=2">two</a></html>',
            "text/html",
        ),
        "https://example.com/?id=1": (b"<html>one</html>", "text/html"),
        "https://example.com/?id=2": (b"<html>two</html>", "text/html"),
    }
    children = discover_remote(
        "https://example.com/", "crawl", {"max_depth": 1}, fetch=lambda url: pages[url]
    )
    assert len(children) == 3 and len({c.key for c in children}) == 3
    assert all("?" not in c.provenance["source_url"] for c in children)


def test_site_uses_sitemap_nested_index():
    pages = {
        "https://example.com/sitemap.xml": (
            b"<sitemapindex><sitemap><loc>https://example.com/a.xml</loc></sitemap></sitemapindex>",
            "application/xml",
        ),
        "https://example.com/a.xml": (
            b"<urlset><url><loc>https://example.com/article</loc></url></urlset>",
            "application/xml",
        ),
        "https://example.com/article": (b"<html>fact</html>", "text/html"),
    }
    children = discover_remote(
        "https://example.com/sitemap.xml", "site", {}, fetch=lambda url: pages[url]
    )
    assert len(children) == 1 and children[0].content == b"<html>fact</html>"


def test_git_snapshot_uses_resolved_commit_and_skips_lfs():
    import json
    from io import BytesIO
    from zipfile import ZipFile

    output = BytesIO()
    with ZipFile(output, "w") as archive:
        archive.writestr("repo-commit/README.md", "control fact 42")
        archive.writestr(
            "repo-commit/large.bin", "version https://git-lfs.github.com/spec/v1\noid sha256:x"
        )
    commit = "a" * 40
    pages = {
        "https://api.github.com/repos/o/r/commits/HEAD": (
            json.dumps({"sha": commit}).encode(),
            "application/json",
        ),
        "https://codeload.github.com/o/r/zip/" + commit: (output.getvalue(), "application/zip"),
    }
    children = discover_remote("https://github.com/o/r", "git", {}, fetch=lambda url: pages[url])
    assert len(children) == 1 and children[0].key == "README.md"
    assert children[0].provenance["commit"] == commit


def test_site_feed_inline_content_is_retained():
    content = (
        b"<rss><channel><item><guid>item-42</guid>"
        b"<link>https://example.com/story</link><description>Control fact 42</description>"
        b"</item></channel></rss>"
    )
    children = discover_remote(
        "https://example.com/feed.xml",
        "site",
        {},
        fetch=lambda url: (content, "application/rss+xml"),
    )
    assert len(children) == 1 and b"Control fact 42" in children[0].content
    assert children[0].provenance["feed_entry_id"] == "item-42"


def test_git_snapshot_applies_root_gitignore():
    import json
    from io import BytesIO
    from zipfile import ZipFile

    output = BytesIO()
    with ZipFile(output, "w") as archive:
        archive.writestr("r/.gitignore", "*.secret\n")
        archive.writestr("r/a.secret", "private")
        archive.writestr("r/README.md", "control")

    def fetch(url):
        if "api.github.com" in url:
            return json.dumps({"sha": "b" * 40}).encode(), "application/json"
        return output.getvalue(), "application/zip"

    children = discover_remote("https://github.com/o/r", "git", {}, fetch=fetch)
    assert {c.key for c in children} == {".gitignore", "README.md"}


def test_site_homepage_discovers_robots_sitemap():
    pages = {
        "https://example.com/": (b"<html>home</html>", "text/html"),
        "https://example.com/robots.txt": (
            b"Sitemap: https://example.com/private-map.xml",
            "text/plain",
        ),
        "https://example.com/private-map.xml": (
            b"<urlset><url><loc>https://example.com/story</loc></url></urlset>",
            "application/xml",
        ),
        "https://example.com/story": (b"<html>story</html>", "text/html"),
    }

    def fetch(url):
        if url not in pages:
            raise RuntimeError("optional discovery unavailable")
        return pages[url]

    children = discover_remote("https://example.com/", "site", {}, fetch=fetch)
    assert len(children) == 2 and children[-1].content == b"<html>story</html>"


def test_crawl_does_not_fetch_private_or_cross_origin_links():
    called = []

    def fetch(url):
        called.append(url)
        return b'<html><a href="https://evil.example/private">x</a></html>', "text/html"

    children = discover_remote("https://example.com/", "crawl", {}, fetch=fetch)
    assert len(children) == 1 and [u for u in called if not u.endswith("/robots.txt")] == [
        "https://example.com/"
    ]


def test_crawl_rejects_private_link_before_fetch():
    import pytest

    called = []

    def fetch(url):
        called.append(url)
        return b'<html><a href="https://127.0.0.1/private">x</a></html>', "text/html"

    with pytest.raises(ValueError):
        discover_remote("https://example.com/", "crawl", {}, fetch=fetch)
    assert [u for u in called if not u.endswith("/robots.txt")] == ["https://example.com/"]


def test_generic_fetch_never_follows_redirect(monkeypatch):
    import pytest

    from oam.resources import remote_collection_fetch as module
    from oam.resources.url_fetch import ResourceURLRejected

    class Response:
        status = 302

        def getheader(self, key):
            return "https://evil.example/"

    class Connection:
        def __init__(self, *args):
            pass

        def request(self, *args, **kwargs):
            pass

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(module, "_resolve_public_address", lambda *args: "93.184.216.34")
    monkeypatch.setattr(module, "_PinnedHTTPSConnection", Connection)
    with pytest.raises(ResourceURLRejected):
        module._download("https://example.com/", 1000, 1)


def test_crawl_linked_file_downloads_require_opt_in():
    called = []

    def fetch(url):
        called.append(url)
        return b'<html><a href="/report.pdf">file</a></html>', "text/html"

    discover_remote("https://example.com/", "crawl", {}, fetch=fetch)
    assert [u for u in called if not u.endswith("/robots.txt")] == ["https://example.com/"]


def test_gitlab_and_bitbucket_resolve_exact_revision_before_archive():
    import json
    from io import BytesIO
    from zipfile import ZipFile

    output = BytesIO()
    with ZipFile(output, "w") as archive:
        archive.writestr("r/README.md", "control")
    for repository, api_host, commit_field in [
        ("https://gitlab.com/o/r", "gitlab.com/api/", "id"),
        ("https://bitbucket.org/o/r", "api.bitbucket.org/", "hash"),
    ]:
        called = []

        def fetch(url, called=called, api_host=api_host, commit_field=commit_field):
            called.append(url)
            if api_host in url and len(called) == 1:
                return json.dumps({commit_field: "c" * 40}).encode(), "application/json"
            return output.getvalue(), "application/zip"

        children = discover_remote(repository, "git", {"ref": "main"}, fetch=fetch)
        assert children[0].provenance["commit"] == "c" * 40
        assert "c" * 40 in called[1]


def test_robots_denial_prevents_page_fetch():
    import pytest

    called = []

    def fetch(url):
        called.append(url)
        return b"User-agent: *\nDisallow: /private", "text/plain"

    with pytest.raises(ValueError, match="robots"):
        _discover_remote("https://example.com/private", "web", {}, fetch=fetch)
    assert called == ["https://example.com/robots.txt"]


def test_same_origin_redirect_rechecks_dns_before_second_request(monkeypatch):
    from oam.resources import remote_collection_fetch as module

    resolved = []
    requested = []

    class Response:
        def __init__(self, status):
            self.status = status

        def getheader(self, name, default=None):
            return {"Location": "/next", "Content-Type": "text/html"}.get(name, default)

        def read(self, size):
            return b"<html>control</html>"

    class Connection:
        def __init__(self, *args):
            pass

        def request(self, method, target, **kwargs):
            requested.append(target)

        def getresponse(self):
            return Response(302 if len(requested) == 1 else 200)

        def close(self):
            pass

    def resolve(host, port):
        resolved.append(host)
        return "93.184.216.34"

    monkeypatch.setattr(module, "_resolve_public_address", resolve)
    monkeypatch.setattr(module, "_PinnedHTTPSConnection", Connection)
    body, media = module._download("https://example.com/", 1000, 1)
    assert body == b"<html>control</html>" and media == "text/html"
    assert requested == ["/", "/next"] and resolved == ["example.com", "example.com"]


def test_total_budget_cannot_be_raised_and_partial_is_explicit():
    from types import SimpleNamespace

    pages = {
        "https://example.com/robots.txt": (b"User-agent: *\nAllow: /", "text/plain"),
        "https://example.com/": (b'<html><a href="/next">next</a></html>', "text/html"),
        "https://example.com/next": (b"x" * 100, "text/html"),
    }
    children = _discover_remote(
        "https://example.com/",
        "crawl",
        {"max_total_bytes": 999999},
        SimpleNamespace(max_bytes=80, url_fetch_timeout_seconds=30),
        fetch=lambda url: pages[url],
    )
    assert len(children) == 1 and children.limited and "byte" in children.reason


def test_empty_nested_discovery_is_request_bounded():
    def fetch(url):
        if url.endswith("robots.txt"):
            return b"User-agent: *\nAllow: /", "text/plain"
        number = int(url.rsplit("/", 1)[-1])
        return (
            (
                f"<sitemapindex><sitemap><loc>https://example.com/{number + 1}"
                "</loc></sitemap></sitemapindex>"
            ).encode(),
            "application/xml",
        )

    children = _discover_remote("https://example.com/0", "site", {"max_requests": 3}, fetch=fetch)
    assert not children and children.limited and "request" in children.reason


def test_failed_child_preserves_successes_and_has_safe_member_identity():
    from oam.resources.url_fetch import ResourceFetchUnavailable

    pages = {
        "https://example.com/robots.txt": (b"User-agent: *\nAllow: /", "text/plain"),
        "https://example.com/": (
            b'<html><a href="/ok">ok</a><a href="/bad?token=secret">bad</a></html>',
            "text/html",
        ),
        "https://example.com/ok": (b"<html>ok</html>", "text/html"),
    }
    calls = []

    def fetch(url):
        calls.append(url)
        if url not in pages:
            raise ResourceFetchUnavailable("timeout secret")
        return pages[url]

    for _ in range(2):
        children = _discover_remote("https://example.com/", "crawl", {}, fetch=fetch)
        assert len(children) == 2 and children.limited
        assert children.failures[0]["source_url"] == "https://example.com/bad"
        assert len(children.failures[0]["key"]) == 64
        assert "secret" not in str(children.failures)
    assert calls.count("https://example.com/bad?token=secret") == 2


def test_auto_raw_github_preserves_filename_and_path():
    calls = []

    def fetch(url):
        calls.append(url)
        if url.endswith("/robots.txt"):
            return b"User-agent: *\nAllow: /", "text/plain"
        return b"control = 42", "text/plain"

    children = _discover_remote(
        "https://github.com/o/r/blob/main/src/control.py", "auto", {}, fetch=fetch
    )
    assert children[0].filename == "control.py"
    assert children[0].provenance["path"] == "src/control.py"
    assert calls[-1] == "https://raw.githubusercontent.com/o/r/main/src/control.py"


def test_options_reject_wrong_types_and_unknown_keys():
    import pytest

    for options in (
        {"max_pages": "2"},
        {"max_depth": float("nan")},
        {"max_pages": True},
        {"unknown": 1},
        {"exclude_paths": "/x"},
    ):
        with pytest.raises(ValueError):
            _discover_remote(
                "https://example.com/", "web", options, fetch=lambda url: (b"allow", "text/plain")
            )


def test_include_exclude_paths_are_segment_safe():
    pages = {
        "https://example.com/robots.txt": (b"User-agent: *\nAllow: /", "text/plain"),
        "https://example.com/docs": (
            b'<html><a href="/docs/a?q=1">a</a><a href="/docs-old">bad</a>'
            b'<a href="/docs/private/a">skip</a></html>',
            "text/html",
        ),
        "https://example.com/docs/a?q=1": (b"<html>ok</html>", "text/html"),
    }
    children = _discover_remote(
        "https://example.com/docs",
        "crawl",
        {"include_paths": ["/docs"], "exclude_paths": ["/docs/private"]},
        fetch=lambda url: pages[url],
    )
    assert len(children) == 2


def test_redirect_path_and_destination_robots_are_enforced():
    import pytest

    for destination, options in [
        ("https://example.com/outside", {"include_paths": ["/docs"]}),
        ("https://other.example/private", {"approved_origins": ["https://other.example/"]}),
    ]:
        calls = []

        def fetch(url, calls=calls, destination=destination):
            calls.append(url)
            if url.endswith("/robots.txt"):
                return (
                    b"User-agent: *\nDisallow: /private"
                    if "other.example" in url
                    else b"User-agent: *\nAllow: /"
                ), "text/plain"
            return destination.encode(), "application/x-oam-redirect"

        with pytest.raises(ValueError):
            _discover_remote("https://example.com/docs", "web", options, fetch=fetch)
        assert destination not in calls


def test_cloud_document_link_requires_owner_snapshot_before_public_discovery():
    import pytest

    from oam.resources.remote_collection import validate_remote_source

    for link in ("https://team.feishu.cn/wiki/node", "https://alidocs.dingtalk.com/i/nodes/node"):
        with pytest.raises(ValueError, match="cloud"):
            validate_remote_source(link)
    validate_remote_source("https://open.feishu.cn/document/server-docs/docs/docs-overview")


def test_crawl_keeps_https_pages_beside_non_web_links():
    def fetch(url):
        if url.endswith("/robots.txt"):
            return b"User-agent: *\nAllow: /", "text/plain"
        if url.endswith("/child"):
            return b"<p>linked content</p>", "text/html"
        return b'<a href="tel:123">Call</a><a href="/child">Read</a>', "text/html"

    result = discover_remote("https://example.org/", "crawl", {"max_depth": 1}, fetch=fetch)
    assert [r.provenance["source_url"] for r in result] == [
        "https://example.org/",
        "https://example.org/child",
    ]


def test_inline_feed_reports_a_truncated_manifest():
    body = (
        b"<rss><channel>"
        + b"".join(
            b"<item><guid>" + key + b"</guid><description>news</description></item>"
            for key in (b"a", b"b")
        )
        + b"</channel></rss>"
    )

    def fetch(url):
        return (
            (b"User-agent: *\nAllow: /", "text/plain")
            if url.endswith("/robots.txt")
            else (body, "application/rss+xml")
        )

    result = discover_remote("https://example.org/feed", "site", {"max_pages": 1}, fetch=fetch)
    assert [r.provenance["feed_entry_id"] for r in result] == ["a"]
    assert result.limited
