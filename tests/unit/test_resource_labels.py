import pytest
from pydantic import TypeAdapter, ValidationError

from oam.contracts.resources import (
    MAX_RESOURCE_LABELS,
    DocumentLabels,
    ResourceLabel,
    ResourceLabelsRequest,
)

LABELS = TypeAdapter(DocumentLabels)
FILTER_LABEL = TypeAdapter(ResourceLabel)


def test_document_labels_trim_and_deduplicate_in_first_seen_order():
    assert LABELS.validate_python(
        [" work ", "source:user_upload", "work", "source:clinic_export"]
    ) == ["work", "source:user_upload", "source:clinic_export"]


@pytest.mark.parametrize(
    "label",
    ["source:", "owner:", "owner:self", "owner:dependent"],
)
def test_document_labels_reject_empty_reserved_values_and_owner_assignment(label):
    with pytest.raises(ValidationError):
        LABELS.validate_python(["work", label])
    with pytest.raises(ValidationError):
        ResourceLabelsRequest(labels=["work", label])


@pytest.mark.parametrize(
    "labels",
    [
        [""],
        ["   "],
        ["a,b"],
        ["line\nbreak"],
        ["x" * 129],
        [str(i) for i in range(MAX_RESOURCE_LABELS + 1)],
    ],
)
def test_document_labels_reject_invalid_values_and_counts(labels):
    with pytest.raises(ValidationError):
        LABELS.validate_python(labels)


def test_filter_label_accepts_any_well_formed_reserved_value():
    for label in (
        "source:user_upload",
        "source:clinic_export",
        "owner:self",
        "owner:dependent",
        "Owner:self",
    ):
        assert FILTER_LABEL.validate_python(label) == label
    for label in ("source:", "owner:"):
        with pytest.raises(ValidationError):
            FILTER_LABEL.validate_python(label)
