"""Robots policies are fetched through the same pinned public transport."""

from urllib.parse import urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser


class RobotsPolicies:
    def __init__(self, fetch):
        self.fetch = fetch
        self.policies = {}

    def allowed(self, url):
        parsed = urlsplit(url)
        root = urlunsplit((parsed.scheme, parsed.netloc, "/robots.txt", "", ""))
        if url == root:
            return True
        if root not in self.policies:
            body, _ = self.fetch(root)
            parser = RobotFileParser(root)
            parser.parse(body.decode("utf-8", errors="replace").splitlines())
            self.policies[root] = parser
        return self.policies[root].can_fetch("OAM-Resource", url)
