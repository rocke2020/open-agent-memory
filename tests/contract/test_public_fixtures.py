from pathlib import Path

from oam.contracts.evidence import EvidenceAppendRequest
from oam.contracts.memory_settings import MemorySettingsPatch
from oam.contracts.profile import ProfileRefreshRequest
from oam.contracts.resources import EvidenceResourceCreate
from oam.contracts.search import SearchRequest

FIXTURES = Path(__file__).parents[2] / "conformance" / "fixtures" / "contracts"


def test_public_request_fixtures_validate_against_the_runtime_contracts() -> None:
    fixtures = {
        "evidence-append.json": EvidenceAppendRequest,
        "resource-create.json": EvidenceResourceCreate,
        "search-fast.json": SearchRequest,
        "profile-defaults.json": MemorySettingsPatch,
        "profile-refresh.json": ProfileRefreshRequest,
    }

    validated = {
        name: contract.model_validate_json((FIXTURES / name).read_text(encoding="utf-8"))
        for name, contract in fixtures.items()
    }

    assert validated["evidence-append.json"].messages[1].learning_eligible is False
    assert validated["search-fast.json"].recall_level.value == "fast"
    assert validated["profile-refresh.json"].instruction == "Summarize the user's enduring context."
    defaults = validated["profile-defaults.json"]
    assert defaults.profile_max_input_tokens == 1_000_000
    assert defaults.profile_refresh_after_consolidation is False
    assert defaults.profile_refresh_cron == "0 3 * * *"
