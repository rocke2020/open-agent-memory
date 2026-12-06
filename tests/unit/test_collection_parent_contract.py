from oam.resources import collection_imports


def test_member_source_identity_is_scoped_and_independent_of_content():
    assert collection_imports.member_source_id(
        "a", "docs/a.md"
    ) == collection_imports.member_source_id("a", "docs/a.md")
    assert collection_imports.member_source_id(
        "a", "docs/a.md"
    ) != collection_imports.member_source_id("b", "docs/a.md")
