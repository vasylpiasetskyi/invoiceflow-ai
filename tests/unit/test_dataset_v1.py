"""The committed dataset v1 is intact and still reproducible from the generator."""

from importlib.metadata import version
from pathlib import Path

import pytest

from evals.dataset.build import DATASETS, build
from evals.dataset.manifest import load_manifest, verify
from evals.dataset.models import DocumentTruth

V1 = DATASETS / "v1"


def test_v1_matches_its_manifest() -> None:
    assert verify(V1) == []


def test_v1_truth_files_parse() -> None:
    documents = sorted((V1 / "documents").glob("*.json"))

    assert len(documents) == load_manifest(V1)["count"]
    for path in documents:
        DocumentTruth.model_validate_json(path.read_text())


def test_generator_reproduces_v1(tmp_path: Path) -> None:
    manifest = load_manifest(V1)
    for name, pinned in manifest["packages"].items():
        if version(name) != pinned:
            pytest.fail(f"{name} {version(name)} differs from {pinned} that rendered v1")

    rebuilt = build(
        "v1",
        seed=manifest["seed"],
        count=manifest["count"],
        root=tmp_path,
        commit=manifest["generator_commit"],
    )

    assert load_manifest(rebuilt) == manifest
