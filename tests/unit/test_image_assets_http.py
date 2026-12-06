from pathlib import Path

import httpx

from oam.api.app import create_app
from oam.db.sources import SourceNotFound


async def test_version_checked_asset_opening():
    class Runtime:
        def get_resource_original(self, actor, user_id, resource_id, *, version=None, asset=None):
            if version != 2:
                raise SourceNotFound(resource_id)
            return (asset or "raw").encode(), "image/png"

    app = create_app(Path("configs/oam.yaml"), runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer synthetic"},
    ) as client:
        old = await client.get("/v1/users/lin/resources/r/original?version=1")
        missing = await client.get("/v1/users/lin/resources/r/original?asset=image:0001")
        first = await client.get("/v1/users/lin/resources/r/original?version=2&asset=image:0001")
        second = await client.get("/v1/users/lin/resources/r/original?version=2&asset=image:0002")
    assert old.status_code == 404
    assert missing.status_code == 422
    assert first.content == b"image:0001"
    assert second.content == b"image:0002"


def test_runtime_resolves_physical_tiff_asset_and_checks_version(monkeypatch):
    from contextlib import nullcontext
    from io import BytesIO
    from types import SimpleNamespace

    from PIL import Image
    from test_image_assets import limits

    from oam.api.runtime import DatabaseRuntime
    from oam.db.inspection import SourceInspector

    stream = BytesIO()
    Image.new("RGB", (8, 8), "red").save(
        stream, format="TIFF", save_all=True, append_images=[Image.new("RGB", (8, 8), "blue")]
    )
    seen = []

    def original(self, connection, authority, resource_id, *, expected_version):
        seen.append(expected_version)
        return stream.getvalue(), "image/tiff"

    monkeypatch.setattr(SourceInspector, "get_original", original)
    runtime = SimpleNamespace(
        pool=SimpleNamespace(connection=lambda: nullcontext(None)),
        _authorize=lambda *a: None,
        config=SimpleNamespace(resource=limits()),
    )
    first, _ = DatabaseRuntime.get_resource_original(
        runtime, None, "lin", "r", version=2, asset="page:0001"
    )
    second, mime = DatabaseRuntime.get_resource_original(
        runtime, None, "lin", "r", version=2, asset="page:0002"
    )
    assert seen == [2, 2]
    assert mime == "image/png"
    assert Image.open(BytesIO(first)).getpixel((0, 0)) == (255, 0, 0)
    assert Image.open(BytesIO(second)).getpixel((0, 0)) == (0, 0, 255)
