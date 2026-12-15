import subprocess
from pathlib import Path

import pytest

from evals.dataset.build import build, main
from evals.dataset.manifest import (
    DirtyTreeError,
    git_commit,
    load_manifest,
    verify,
)

COMMIT = "0" * 40


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build("v0", seed=5, count=20, root=tmp_path_factory.mktemp("datasets"), commit=COMMIT)


def copy_of(built: Path, tmp_path: Path) -> Path:
    target = tmp_path / built.name
    for path in built.rglob("*"):
        if path.is_file():
            destination = target / path.relative_to(built)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(path.read_bytes())
    return target


def test_manifest_describes_the_dataset(built: Path) -> None:
    manifest = load_manifest(built)

    assert manifest["dataset_version"] == "v0"
    assert manifest["synthetic"] is True
    assert manifest["seed"] == 5
    assert manifest["count"] == 20
    assert manifest["generator_commit"] == COMMIT
    assert set(manifest["packages"]) == {"reportlab", "pypdf"}
    counts = manifest["counts"]
    assert sum(counts["layouts"].values()) == 20
    assert sum(counts["problems"].values()) + counts["clean"] == 20
    assert sum(counts["pages"].values()) == 20
    # 20 PDFs, 20 truth files, suppliers and purchase orders; not the manifest itself.
    assert len(manifest["files"]) == 42
    assert "manifest.json" not in manifest["files"]


def test_intact_dataset_verifies(built: Path) -> None:
    assert verify(built) == []


def test_verify_reports_changed_missing_and_extra_files(built: Path, tmp_path: Path) -> None:
    folder = copy_of(built, tmp_path)
    (folder / "documents" / "inv-0001.json").write_text("{}")
    (folder / "documents" / "inv-0002.pdf").unlink()
    (folder / "documents" / "notes.txt").write_text("extra")

    assert verify(folder) == [
        "missing: documents/inv-0002.pdf",
        "not in manifest: documents/notes.txt",
        "changed: documents/inv-0001.json",
    ]


def test_readme_is_not_checksummed(built: Path, tmp_path: Path) -> None:
    folder = copy_of(built, tmp_path)
    (folder / "README.md").write_text("Edited by hand.")

    assert verify(folder) == []


def test_same_seed_gives_the_same_checksums(built: Path, tmp_path: Path) -> None:
    again = build("v0", seed=5, count=20, root=tmp_path, commit=COMMIT)

    assert load_manifest(again)["files"] == load_manifest(built)["files"]


def test_build_refuses_an_existing_version(built: Path) -> None:
    with pytest.raises(FileExistsError):
        build("v0", seed=5, count=20, root=built.parent, commit=COMMIT)


def init_repo(path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)  # noqa: S603, S607

    git("init", "-q")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    (path / "file.txt").write_text("one")
    git("add", "file.txt")
    git("commit", "-q", "-m", "init")


def test_git_commit_of_a_clean_tree(tmp_path: Path) -> None:
    init_repo(tmp_path)

    assert len(git_commit(tmp_path)) == 40


def test_git_commit_refuses_uncommitted_changes(tmp_path: Path) -> None:
    init_repo(tmp_path)
    (tmp_path / "file.txt").write_text("two")

    with pytest.raises(DirtyTreeError):
        git_commit(tmp_path)


def test_cli_verify(
    built: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("evals.dataset.build.DATASETS", built.parent)

    assert main(["--version", "v0", "--verify"]) == 0
    assert "v0: ok" in capsys.readouterr().out


def test_cli_verify_fails_on_a_changed_file(
    built: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = copy_of(built, tmp_path)
    (folder / "suppliers.json").write_text("[]")
    monkeypatch.setattr("evals.dataset.build.DATASETS", tmp_path)

    assert main(["--version", "v0", "--verify"]) == 1
    assert "changed: suppliers.json" in capsys.readouterr().out


def test_cli_build_needs_seed_and_count() -> None:
    with pytest.raises(SystemExit):
        main(["--version", "v9"])


def test_git_commit_refuses_untracked_files(tmp_path: Path) -> None:
    init_repo(tmp_path)
    (tmp_path / "new_module.py").write_text("")

    with pytest.raises(DirtyTreeError):
        git_commit(tmp_path)


def test_git_commit_ignores_gitignored_files(tmp_path: Path) -> None:
    init_repo(tmp_path)
    (tmp_path / ".git" / "info" / "exclude").write_text("scratch/\n")
    (tmp_path / "scratch").mkdir()
    (tmp_path / "scratch" / "notes.txt").write_text("local only")

    assert len(git_commit(tmp_path)) == 40
