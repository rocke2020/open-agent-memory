"""Load prompts for stored Profile publication and transient Reflect generation."""

from importlib.resources import files

PROFILE_SYSTEM = (
    files("oam.profiles").joinpath("prompt.txt").read_text(encoding="utf-8").rstrip("\n")
)
REFLECT_SYSTEM = (
    files("oam.profiles").joinpath("reflect-prompt.txt").read_text(encoding="utf-8").rstrip("\n")
)
