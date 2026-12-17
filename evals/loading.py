"""Read ground truth, predictions files and their run details, with checks."""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from evals.dataset.manifest import verify
from evals.dataset.models import DocumentTruth
from evals.predictions import Prediction


class PredictionsError(ValueError):
    """The predictions file cannot be scored as it is."""


def load_truths(dataset_dir: Path) -> list[DocumentTruth]:
    """Ground truth of a dataset version, after checking its files against the manifest."""
    errors = verify(dataset_dir)
    if errors:
        raise PredictionsError(f"dataset {dataset_dir.name} does not match its manifest: {errors}")
    paths = sorted((dataset_dir / "documents").glob("*.json"))
    return [DocumentTruth.model_validate_json(path.read_text()) for path in paths]


def load_predictions(path: Path, doc_ids: set[str]) -> list[Prediction]:
    """Read and check a predictions file. Any bad line stops the run with its line number."""
    return load_prediction_files([path], doc_ids)


def load_prediction_files(paths: Sequence[Path], doc_ids: set[str]) -> list[Prediction]:
    """Read several predictions files. A document predicted twice by the same model and
    prompt, in one file or across files, is an error."""
    predictions: list[Prediction] = []
    seen: dict[tuple[str, str, str], str] = {}
    for path in paths:
        if not path.is_file():
            raise PredictionsError(f"no predictions file at {path}")
        found = 0
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            if not line.strip():
                continue
            where = f"{path.name} line {number}"
            try:
                prediction = Prediction.model_validate_json(line)
            except ValidationError as error:
                raise PredictionsError(f"{where}: {error}") from error
            if prediction.doc_id not in doc_ids:
                raise PredictionsError(f"{where}: unknown doc_id {prediction.doc_id}")
            key = (prediction.model, prediction.prompt_version, prediction.doc_id)
            if key in seen:
                raise PredictionsError(
                    f"{where}: second prediction for {prediction.doc_id} by {prediction.model} "
                    f"(prompt {prediction.prompt_version}); the first is in {seen[key]}"
                )
            seen[key] = where
            predictions.append(prediction)
            found += 1
        if not found:
            raise PredictionsError(f"{path.name} has no predictions")
    return predictions


def read_run_meta(predictions_path: Path) -> dict[str, Any] | None:
    """Run details that `evals.extract` wrote next to a predictions file, if any."""
    meta = predictions_path.with_suffix(".meta.json")
    if not meta.exists():
        return None
    data = json.loads(meta.read_text())
    return data if isinstance(data, dict) else None
