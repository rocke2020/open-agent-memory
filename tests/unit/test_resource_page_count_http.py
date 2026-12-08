"""Read the physical count through resource details with real original decoders."""

from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pypdf import PdfWriter
from test_structured_files import package

from oam.api.app import create_app
from oam.api.runtime import DatabaseRuntime
from oam.config import load_config
from oam.contracts.resources import ResourceMediaType
from oam.db.inspection import SourceInspector

ROOT = Path(__file__).parents[2]
CONFIG = ROOT / "configs/oam.yaml"
RESOURCE = "/v1/users/lin/resources/r"


def blank_pdf():
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=100, height=100)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def blank_presentation(namespace="http://schemas.openxmlformats.org/presentationml/2006/main"):
    return package(
        {
            "ppt/presentation.xml": (
                f'<p:presentation xmlns:p="{namespace}">'
                "<p:sldIdLst><p:sldId/><p:sldId/></p:sldIdLst></p:presentation>"
            ),
            "ppt/slides/slide1.xml": "<slide/>",
            "ppt/slides/slide2.xml": "<slide/>",
            "ppt/slides/unreferenced.xml": "<slide/>",
        }
    )


@pytest.mark.parametrize(
    ("media_type", "content", "expected"),
    [
        (ResourceMediaType.PDF, blank_pdf(), 3),
        (ResourceMediaType.PPTX, blank_presentation(), 2),
        (
            ResourceMediaType.PPTX,
            blank_presentation("http://purl.oclc.org/ooxml/presentationml/main"),
            2,
        ),
        (
            ResourceMediaType.PPT,
            (ROOT / "tests/fixtures/legacy/incorrect_slide_order.ppt").read_bytes(),
            3,
        ),
        (
            ResourceMediaType.ODP,
            package(
                {
                    "content.xml": (
                        "<o:document-content "
                        'xmlns:o="urn:oasis:names:tc:opendocument:xmlns:office:1.0"'
                        ' xmlns:d="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0">'
                        "<o:body><o:presentation><d:page><d:frame><d:object>"
                        "<o:document><o:body><o:drawing><d:page/></o:drawing></o:body></o:document>"
                        "</d:object></d:frame></d:page></o:presentation></o:body>"
                        "</o:document-content>"
                    )
                }
            ),
            1,
        ),
        (ResourceMediaType.PDF, b"%PDF-unreadable", None),
    ],
    ids=["blank-pdf", "blank-pptx", "strict-pptx", "legacy-ppt", "nested-odp", "unreadable-pdf"],
)
async def test_resource_details_count_blank_pages_from_original(
    monkeypatch, media_type, content, expected
):
    from oam.db.pdf_renditions import PdfRenditionRepository

    monkeypatch.setattr(PdfRenditionRepository, "summary", lambda *args, **kwargs: None)
    calls = []
    details = {"resource_id": "r", "media_type": media_type, "active_version": 2, "passages": []}

    class Runtime:
        config = load_config(CONFIG).config
        pool = SimpleNamespace(connection=lambda: nullcontext(object()))
        get_resource = DatabaseRuntime.get_resource

        def _authorize(self, connection, actor, user_id, permission):
            assert (user_id, permission) == ("lin", "memory:read")
            return object()

    def get_resource(self, connection, authority, resource_id, *, page):
        assert resource_id == "r"
        return details.copy()

    def get_original(self, connection, authority, resource_id, *, expected_version):
        calls.append((resource_id, expected_version))
        return content, media_type

    monkeypatch.setattr(SourceInspector, "get_resource", get_resource)
    monkeypatch.setattr(SourceInspector, "get_original", get_original)
    app = create_app(CONFIG, runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer synthetic"},
    ) as client:
        ordinary = await client.get(RESOURCE)
        counted = await client.get(RESOURCE, params={"include_page_count": "true"})
    assert ordinary.status_code == counted.status_code == 200
    assert ordinary.json() == details
    assert counted.json() == (
        {**details, "page_count": expected} if expected is not None else details
    )
    assert calls == [("r", 2)]
