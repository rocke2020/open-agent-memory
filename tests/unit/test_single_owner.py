import pytest

from oam.config import ConfigurationError, load_config
from oam.paths import default_config_path


@pytest.mark.parametrize(
    "conflict",
    [
        "OAM_DATABASE_REQUIRE_RLS",
        "OAM_API_DSN",
        "OAM_MIGRATION_DSN",
        "OAM_WORKER_CONTENT_DSN",
        "OAM_WORKER_QUEUE_DSN",
    ],
)
def test_single_url_rejects_conflicting_configuration(conflict):
    with pytest.raises(ConfigurationError, match="OAM_DATABASE_URL"):
        load_config(
            default_config_path(),
            environment={"OAM_DATABASE_URL": "postgresql://localhost/db", conflict: "true"},
        )


def test_single_url_resolves_every_role_without_serializing_credentials():
    db = load_config(
        default_config_path(), environment={"OAM_DATABASE_URL": "postgresql://secret@localhost/db"}
    ).config.database
    assert {
        db.api_dsn_env,
        db.migration_dsn_env,
        db.worker_queue_dsn_env,
        db.worker_content_dsn_env,
    } == {"OAM_DATABASE_URL"}
    assert "secret" not in db.model_dump_json()


@pytest.mark.parametrize("value", ["", "   "])
def test_empty_single_url_cannot_select_libpq_defaults(value):
    with pytest.raises(ConfigurationError, match="OAM_DATABASE_URL"):
        load_config(default_config_path(), environment={"OAM_DATABASE_URL": value})
