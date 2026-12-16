"""Dataset manifest: what a dataset version contains, how it was made, and file checksums.

The checksums make a committed dataset tamper-evident: any edited, added or removed
file shows up in `verify`. A changed dataset is a new version folder, never an edit.
"""

import hashlib
import json
import subprocess
from collections import Counter
from importlib.metadata import version
from pathlib import Path
from typing import Any

from evals.dataset.generate import MAX_LINES, Dataset

MANIFEST = "manifest.json"
README = "README.md"
# Files written by hand next to the generated ones; they are not checksummed.
NOT_CHECKSUMMED = frozenset({MANIFEST, README})
# Packages whose versions change the PDF bytes.
RENDER_PACKAGES = ("reportlab", "pypdf")


class DirtyTreeError(RuntimeError):
    """The working tree has uncommitted changes, so no commit describes the generator."""


def git_commit(repo: Path) -> str:
    """The commit the generator runs from. Refuses a working tree with changes."""
    status = subprocess.run(
        ["git", "status", "--porcelain"],  # untracked files count; ignored ones do not  # noqa: S607
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    if status.stdout.strip():
        raise DirtyTreeError("commit the generator before generating a dataset version")
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],  # noqa: S607
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return head.stdout.strip()


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def file_checksums(folder: Path) -> dict[str, str]:
    """SHA-256 of every generated file, by path relative to the folder."""
    return {
        path.relative_to(folder).as_posix(): sha256(path)
        for path in sorted(folder.rglob("*"))
        if path.is_file() and path.relative_to(folder).as_posix() not in NOT_CHECKSUMMED
    }


def build_manifest(
    dataset: Dataset,
    folder: Path,
    *,
    dataset_version: str,
    generator_commit: str,
    page_counts: dict[str, int],
) -> dict[str, Any]:
    documents = dataset.documents
    problems = Counter(doc.problems[0].kind.value for doc in documents if doc.problems)
    return {
        "dataset_version": dataset_version,
        "synthetic": True,
        "seed": dataset.seed,
        "count": len(documents),
        "generator_commit": generator_commit,
        "packages": {name: version(name) for name in RENDER_PACKAGES},
        "counts": {
            "layouts": dict(sorted(Counter(doc.layout for doc in documents).items())),
            "currencies": dict(
                sorted(Counter(doc.invoice.currency or "" for doc in documents).items())
            ),
            "problems": dict(sorted(problems.items())),
            "clean": sum(1 for doc in documents if not doc.problems),
            "long_invoices": sum(1 for doc in documents if len(doc.invoice.line_items) > MAX_LINES),
            "pages": {
                str(pages): count for pages, count in sorted(Counter(page_counts.values()).items())
            },
            "suppliers": len(dataset.suppliers),
            "purchase_orders": len(dataset.purchase_orders),
        },
        "files": file_checksums(folder),
    }


def write_manifest(folder: Path, manifest: dict[str, Any]) -> None:
    (folder / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")


def load_manifest(folder: Path) -> dict[str, Any]:
    manifest: dict[str, Any] = json.loads((folder / MANIFEST).read_text())
    return manifest


def verify(folder: Path) -> list[str]:
    """Differences between the folder and its manifest. Empty means it is intact."""
    expected: dict[str, str] = load_manifest(folder)["files"]
    actual = file_checksums(folder)
    errors = [f"missing: {name}" for name in sorted(expected.keys() - actual.keys())]
    errors += [f"not in manifest: {name}" for name in sorted(actual.keys() - expected.keys())]
    errors += [
        f"changed: {name}"
        for name in sorted(expected.keys() & actual.keys())
        if expected[name] != actual[name]
    ]
    return errors
