"""Build or verify a versioned dataset under `evals/dataset/<version>/`.

    uv run python -m evals.dataset.build --version v1 --seed 1 --count 150
    uv run python -m evals.dataset.build --version v1 --verify

Building needs a clean git tree, so the manifest names the exact generator commit.
"""

import argparse
from collections.abc import Sequence
from pathlib import Path

from evals.dataset.generate import generate, write_dataset
from evals.dataset.manifest import build_manifest, git_commit, verify, write_manifest
from evals.dataset.selfcheck import page_count

DATASETS = Path(__file__).resolve().parent
REPO = DATASETS.parents[1]


def build(
    version: str, seed: int, count: int, *, root: Path = DATASETS, commit: str | None = None
) -> Path:
    """Generate, self-check and write a dataset version with its manifest."""
    generator_commit = commit or git_commit(REPO)
    folder = root / version
    dataset = generate(seed=seed, count=count)
    write_dataset(dataset, folder)
    pages = {
        doc.doc_id: page_count((folder / "documents" / f"{doc.doc_id}.pdf").read_bytes())
        for doc in dataset.documents
    }
    manifest = build_manifest(
        dataset,
        folder,
        dataset_version=version,
        generator_commit=generator_commit,
        page_counts=pages,
    )
    write_manifest(folder, manifest)
    return folder


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build or verify a versioned dataset.")
    parser.add_argument("--version", required=True, help="folder name, for example v1")
    parser.add_argument("--seed", type=int)
    parser.add_argument("--count", type=int)
    parser.add_argument("--verify", action="store_true", help="only check files against manifest")
    args = parser.parse_args(argv)

    if args.verify:
        errors = verify(DATASETS / args.version)
        for error in errors:
            print(error)
        print(f"{args.version}: {'FAILED' if errors else 'ok'}")
        return 1 if errors else 0

    if args.seed is None or args.count is None:
        parser.error("--seed and --count are required to build")
    folder = build(args.version, args.seed, args.count)
    print(f"built {folder}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
