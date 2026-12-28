"""Single-owner rendering of OAM's frozen role-based migrations 0001–0070."""

import re

# Only these historical blocks contain dynamic role or policy DDL. Leave data
# validation, identity renaming and vector conversion DO blocks intact.
_ROLE_BLOCKS = re.compile(
    r"^DO \$(roles|policies|replace_policies)\$.*?^\$\1\$;"
    r"|^DO \$\$ BEGIN\n    CREATE ROLE oam_capacity_owner .*?END \$\$;",
    re.MULTILINE | re.DOTALL,
)
# These top-level statements in the frozen files contain no nested semicolons.
# Keep REVOKE FROM PUBLIC and use the caller's privileges for every function.
_ROLE_DDL = re.compile(
    r"^(?:GRANT |CREATE POLICY |ALTER FUNCTION [^;]*?OWNER TO |"
    r"ALTER TABLE \w+ (?:ENABLE|FORCE) ROW LEVEL SECURITY)[^;]*;",
    re.MULTILINE,
)


def single_owner_sql(version: int, source: str) -> str:
    if version > 70:
        return source
    return _ROLE_DDL.sub("", _ROLE_BLOCKS.sub("", source)).replace(
        "SECURITY DEFINER", "SECURITY INVOKER"
    )
