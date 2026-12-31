"""Load prompts for stored Profile publication and transient Reflect generation."""

from importlib.resources import files

PROFILE_SYSTEM = (
    files("oam.profiles").joinpath("prompt.txt").read_text(encoding="utf-8").rstrip("\n")
)
REFLECT_SYSTEM = (
    files("oam.profiles").joinpath("reflect-prompt.txt").read_text(encoding="utf-8").rstrip("\n")
)

STRUCTURED_SYSTEM = (
    REFLECT_SYSTEM.rsplit("\n\n", 1)[0]
    + """

Return one JSON object with exactly two keys. The content value must be a JSON object
matching response_schema, including every required field of every array item. Use the
schema only for the output format. Do not quote the object or add Markdown. The support_ids
value must be an ordered list of unique IDs from inputs[].id or exact_fields[].id that
support the answer. Keep citations separate from content."""
)


def compact_system(system: str) -> str:
    """Extend the default citation contract, preserving any provider output guidance."""
    instructions, separator, blocks = system.partition("\nExisting blocks:\n")
    return (
        "Cite a nested supporting fact directly for its specific conditions. "
        "An Insight and its supporting facts are not independent confirmation. "
        "Never cite support_memory_ids.\n\n"
        + instructions.replace(
            "inputs[].id or exact_fields[].id",
            "inputs[].id, inputs[].supporting_facts[].id or exact_fields[].id",
        ).replace("inputs[].id only", "inputs[].id or inputs[].supporting_facts[].id only")
        + separator
        + blocks
    )
