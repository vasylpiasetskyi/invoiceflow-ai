"""Versioned prompt files. A changed prompt is a new file, never an edit of a used one."""

from dataclasses import dataclass
from importlib.resources import files


@dataclass(frozen=True)
class Prompt:
    id: str  # stored with every extraction, for example "extraction-v1"
    text: str


def load_prompt(task: str, version: str) -> Prompt:
    path = files("invoiceflow.prompts").joinpath(task, f"{version}.md")
    return Prompt(id=f"{task}-{version}", text=path.read_text(encoding="utf-8"))
