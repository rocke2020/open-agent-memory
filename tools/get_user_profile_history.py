"""Download previous saved Profiles from OAM into a fresh local directory."""

import argparse
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import httpx

from oam.contracts.profile import ProfileHistoryPage

PROFILE_OBJECT = re.compile(
    r"(?:#{1,6}[ \t]+[^\n]*\n\s*)?"  # Optional Markdown heading.
    r"(?:```(?:json)?\s*)?"
    r'(\{\s*(?:".*)?\})'  # Empty object or quoted first key, allowing malformed values.
    r"\s*(?:```)?",
    re.IGNORECASE | re.DOTALL,
)


def export_history(
    client: httpx.Client, user_id: str, profile_id: str, output: Path
) -> tuple[int, int]:
    profile = "profile" if profile_id == "user" else f"profiles/{quote(profile_id, safe='')}"
    path = f"/v1/users/{quote(user_id, safe='')}/{profile}/history"
    saved = skipped = 0
    after = None
    while True:
        response = client.get(path, params={"after": after} if after else {})
        response.raise_for_status()
        page = ProfileHistoryPage.model_validate_json(response.content)
        for item in page.items:
            text = item.previous_content
            if not text:
                skipped += 1
                continue
            stamp = (
                datetime.fromisoformat(item.changed_at).strftime("%Y-%m-%d-%H-%M-%S-%f")
                if item.changed_at
                else "unknown"
            )
            # Preserve the original object, including malformed JSON inside Markdown fences.
            extension = "md"
            if match := PROFILE_OBJECT.fullmatch(text.strip()):
                text, extension = match[1], "json"
            name = f"{stamp}-r{item.profile_revision}.{extension}"
            with (output / name).open("x", encoding="utf-8") as stream:
                stream.write(text)
            saved += 1
        if page.next_after is None:
            return saved, skipped
        if after is not None and page.next_after >= after:
            raise ValueError("Profile history cursor did not advance")
        after = page.next_after


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("user_id")
    parser.add_argument("--profile-id", default="user")
    args = parser.parse_args()
    base_url = os.environ.get("OAM_BASE_URL")
    if not base_url:
        parser.error("Set OAM_BASE_URL to your OAM service address")
    key = os.environ.get("OAM_USER_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    root = Path("tmp")
    root.mkdir(exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix="user-profiles-", dir=root))
    try:
        with httpx.Client(
            base_url=base_url, headers=headers, timeout=30, trust_env=False
        ) as client:
            saved, skipped = export_history(client, args.user_id, args.profile_id, output)
    except httpx.HTTPStatusError as exc:
        raise SystemExit(f"History request failed (HTTP {exc.response.status_code})") from None
    except (httpx.HTTPError, OSError, ValueError) as exc:
        raise SystemExit(f"History export failed ({type(exc).__name__}) in {output}") from None
    print(f"Saved {saved} previous Profiles to {output} (skipped {skipped} empty or omitted)")


if __name__ == "__main__":
    main()
