"""Run the extractor over a dataset version and write a predictions file.

    uv run python -m evals.extract --dataset v1 --out evals/runs/v1-qwen3.5-4b.jsonl
    uv run python -m evals.extract --dataset v1 --env-file .env.openai --limit 10 \\
        --max-cost 0.05 --out temp/runs/smoke.jsonl

LLM settings come from the environment and `.env`, or from `--env-file`. Each
document's prediction is appended as soon as it is done, so a stopped run resumes
where it left off when started again with the same arguments. Run details (model,
prompt, settings, hardware, commits) go to `<out>.meta.json`. A finished run is never
overwritten.

A provider error on one document (timeout, bad request, empty answer) is recorded as a
failed extraction and the run goes on. Errors that would fail every document (server
down, bad key, rate limit or no credits) stop the run; nothing is recorded for the
document in progress, so a resume retries it.
"""

import argparse
import asyncio
import platform
import shutil
import subprocess
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from evals.dataset.build import DATASETS, REPO
from evals.dataset.manifest import verify
from evals.metrics import percentile
from evals.predictions import Prediction
from evals.run import RUNS, git_describe
from invoiceflow.extraction.extractor import ExtractionResult, extract_invoice
from invoiceflow.extraction.pdf_text import PdfTextError, extract_pdf_text
from invoiceflow.llm.base import (
    LLMAuthError,
    LLMError,
    LLMRateLimitError,
    LLMUnavailableError,
    Provider,
)
from invoiceflow.llm.factory import create_provider
from invoiceflow.llm.prices import Price, load_prices
from invoiceflow.prompts import Prompt, load_prompt
from invoiceflow.settings import LLMSettings

# These fail every document, so the run stops instead of recording 150 failures.
STOP_ERRORS = (LLMAuthError, LLMRateLimitError, LLMUnavailableError)
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "host.docker.internal"}

Print = Callable[[str], None]


def print_now(line: str) -> None:
    """Progress shows up at once, also when the output goes to a log file."""
    print(line, flush=True)


ContextProbe = Callable[[], Awaitable[int | None]]


class RunError(RuntimeError):
    """The run cannot start or continue as asked."""


class RunSettings(BaseModel):
    """What produced the predictions. A resumed run must use the same settings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    dataset: str
    documents: int
    model: str
    prompt_version: str
    provider: str
    temperature: float | None
    reasoning_effort: str | None
    max_output_tokens: int


class RunMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    settings: RunSettings
    hardware: str | None
    git_commits: list[str]  # more than one when the code changed during a resumed run
    # Context window the local server gave the model (input and output share it).
    # More than one value means the server setting changed during the run.
    server_context_lengths: list[int] = []
    started_at: str
    finished_at: str | None = None


def meta_path(out: Path) -> Path:
    return out.with_suffix(".meta.json")


def dataset_pdfs(dataset_dir: Path, limit: int | None) -> list[Path]:
    """The dataset's PDFs in doc_id order, after checking them against the manifest."""
    if not dataset_dir.is_dir():
        raise RunError(f"no dataset at {dataset_dir}")
    errors = verify(dataset_dir)
    if errors:
        raise RunError(f"dataset {dataset_dir.name} does not match its manifest: {errors}")
    pdfs = sorted((dataset_dir / "documents").glob("*.pdf"))
    return pdfs[:limit] if limit is not None else pdfs


def load_done(out: Path, settings: RunSettings) -> list[Prediction]:
    """Predictions already written by an earlier, stopped run with the same settings."""
    if not out.exists():
        return []
    done: list[Prediction] = []
    for number, line in enumerate(out.read_text().splitlines(), start=1):
        if not line.strip():
            continue
        try:
            prediction = Prediction.model_validate_json(line)
        except ValidationError as error:
            raise RunError(f"{out.name} line {number} is not a prediction: {error}") from error
        if (prediction.model, prediction.prompt_version) != (
            settings.model,
            settings.prompt_version,
        ):
            raise RunError(f"{out.name} line {number} is from another model or prompt")
        done.append(prediction)
    return done


def require_committed_code(out: Path, runs_dir: Path, commit: str) -> None:
    """Runs kept in the repo must be traceable to a commit; experiments can go elsewhere."""
    if commit.endswith("-dirty") and out.resolve().is_relative_to(runs_dir.resolve()):
        raise RunError(
            f"uncommitted changes; runs in {runs_dir.name}/ must come from committed code "
            "(commit first, or write experiments to temp/)"
        )


def start_or_resume(out: Path, settings: RunSettings, hardware: str | None, commit: str) -> RunMeta:
    path = meta_path(out)
    if not path.exists():
        if out.exists():
            raise RunError(f"{out} exists but has no {path.name}; choose another --out")
        return RunMeta(
            settings=settings,
            hardware=hardware,
            git_commits=[commit],
            started_at=_now(),
        )
    meta = RunMeta.model_validate_json(path.read_text())
    if meta.finished_at is not None:
        raise RunError(f"{out} is a finished run; it is never overwritten (choose another --out)")
    if meta.settings != settings:
        changed = [
            name
            for name in RunSettings.model_fields
            if getattr(meta.settings, name) != getattr(settings, name)
        ]
        raise RunError(f"cannot resume {out.name}: settings differ ({', '.join(changed)})")
    if commit not in meta.git_commits:
        meta.git_commits.append(commit)
    return meta


def to_prediction(doc_id: str, prompt: Prompt, result: ExtractionResult) -> Prediction:
    return Prediction(
        doc_id=doc_id,
        model=result.model,
        prompt_version=prompt.id,
        invoice=result.invoice,
        cost_usd=result.cost_usd,
        latency_ms=result.latency_ms,
        attempts=result.attempts,
        input_tokens=result.usage.input_tokens,
        output_tokens=result.usage.output_tokens,
        error=result.error,
        validation_problems=result.problems,
    )


def failed_prediction(
    doc_id: str, model: str, prompt: Prompt, error: str, latency_ms: float | None
) -> Prediction:
    return Prediction(
        doc_id=doc_id,
        model=model,
        prompt_version=prompt.id,
        invoice=None,
        latency_ms=latency_ms,
        error=error,
    )


async def predict(
    pdf: Path, provider: Provider, prompt: Prompt, prices: dict[str, Price]
) -> Prediction:
    """One document. Stop errors are raised; every other failure becomes a prediction."""
    doc_id = pdf.stem
    try:
        # One document at a time, so a short blocking read stalls nothing.
        text = extract_pdf_text(pdf.read_bytes()).text  # noqa: ASYNC240
    except PdfTextError as error:
        return failed_prediction(doc_id, provider.model, prompt, f"pdf: {error}", None)
    started = time.perf_counter()
    try:
        result = await extract_invoice(text, provider, prompt, prices)
    except STOP_ERRORS:
        raise
    except LLMError as error:
        elapsed_ms = (time.perf_counter() - started) * 1000
        message = f"{type(error).__name__}: {error}"
        return failed_prediction(doc_id, provider.model, prompt, message, elapsed_ms)
    return to_prediction(doc_id, prompt, result)


async def run_extraction(
    *,
    dataset: str,
    out: Path,
    provider: Provider,
    settings: LLMSettings,
    prompt: Prompt,
    prices: dict[str, Price],
    limit: int | None = None,
    max_cost: Decimal | None = None,
    hardware: str | None = None,
    datasets: Path = DATASETS,
    git_commit: str | None = None,
    context_probe: ContextProbe | None = None,
    runs_dir: Path = RUNS,
    echo: Print = print_now,
) -> RunMeta:
    """Extract every document not done yet, appending one prediction per line."""
    pdfs = dataset_pdfs(datasets / dataset, limit)
    run_settings = RunSettings(
        dataset=dataset,
        documents=len(pdfs),
        model=provider.model,
        prompt_version=prompt.id,
        provider=settings.llm_provider,
        temperature=settings.llm_temperature,
        reasoning_effort=settings.llm_reasoning_effort,
        max_output_tokens=settings.llm_max_output_tokens,
    )
    commit = git_commit or git_describe(REPO)
    require_committed_code(out, runs_dir, commit)
    meta = start_or_resume(out, run_settings, hardware, commit)
    done = load_done(out, run_settings)
    done_ids = {prediction.doc_id for prediction in done}
    todo = [pdf for pdf in pdfs if pdf.stem not in done_ids]
    if provider.model not in prices:
        echo(f"warning: no price for {provider.model}; cost will be missing from the report")
    if done:
        echo(f"resuming {out.name}: {len(done)} done, {len(todo)} to go")

    out.parent.mkdir(parents=True, exist_ok=True)
    _write_meta(out, meta)
    spent = sum((p.cost_usd or Decimal(0) for p in done), Decimal(0))
    with out.open("a", encoding="utf-8") as lines:
        for pdf in todo:
            if max_cost is not None and spent >= max_cost:
                echo(f"stopped: spent ${spent:.4f}, the --max-cost limit is ${max_cost}")
                break
            try:
                prediction = await predict(pdf, provider, prompt, prices)
            except STOP_ERRORS as error:
                raise RunError(
                    f"stopped at {pdf.stem}: {type(error).__name__}: {error}. "
                    "Fix the cause and run the same command again to resume."
                ) from error
            lines.write(prediction.model_dump_json() + "\n")
            lines.flush()
            done.append(prediction)
            spent += prediction.cost_usd or Decimal(0)
            echo(f"[{len(done)}/{len(pdfs)}] {_progress(prediction)}")
            if context_probe is not None:
                context = await context_probe()  # the model is loaded now
                if context is not None and context not in meta.server_context_lengths:
                    meta.server_context_lengths.append(context)
                    _write_meta(out, meta)

    if len(done) == len(pdfs):
        meta.finished_at = _now()
        _write_meta(out, meta)
    for line in summary(done, total_documents=_dataset_size(datasets / dataset)):
        echo(line)
    return meta


def summary(predictions: Sequence[Prediction], *, total_documents: int) -> list[str]:
    """Counts, cost and latency of the predictions so far, and the cost of a full run."""
    if not predictions:
        return ["no documents done"]
    failed = [p for p in predictions if p.invoice is None]
    latencies = [p.latency_ms for p in predictions if p.latency_ms is not None]
    lines = [
        f"documents: {len(predictions)}, extracted: {len(predictions) - len(failed)}, "
        f"failed: {len(failed)}"
    ]
    p50, p95 = percentile(latencies, 50), percentile(latencies, 95)
    if p50 is not None and p95 is not None:
        lines.append(f"latency per document: p50 {p50 / 1000:.1f} s, p95 {p95 / 1000:.1f} s")
    costs = [p.cost_usd for p in predictions]
    if any(cost is None for cost in costs):
        lines.append("cost: unknown for some documents (no price, or a provider error)")
    known = [cost for cost in costs if cost is not None]
    if known:
        total = sum(known, Decimal(0))
        per_doc = total / len(known)
        lines.append(
            f"cost: ${total:.4f} for {len(known)} documents, ${per_doc:.5f} per document, "
            f"about ${per_doc * total_documents:.2f} for all {total_documents} (estimate)"
        )
    return lines


def detect_hardware() -> str:
    """CPU, GPU and RAM of this machine, for reports on local models."""
    parts: list[str] = []
    gpu = _nvidia_gpu()
    if gpu:
        parts.append(gpu)
    parts.append(_cpu_name())
    ram = _ram_gb()
    if ram:
        parts.append(f"{ram} GB RAM")
    return ", ".join(parts)


def is_local(base_url: str) -> bool:
    return (urlsplit(base_url).hostname or "") in LOCAL_HOSTS


async def ollama_context_length(
    base_url: str, model: str, transport: httpx.AsyncBaseTransport | None = None
) -> int | None:
    """The context window Ollama gave the loaded model, or None if that cannot be read.

    The OpenAI-compatible API has no field for it, so this asks Ollama's own API.
    """
    root = base_url.rstrip("/").removesuffix("/v1")
    try:
        async with httpx.AsyncClient(timeout=5, transport=transport) as client:
            response = await client.get(f"{root}/api/ps")
            response.raise_for_status()
            loaded = response.json().get("models", [])
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    for item in loaded:
        if model in (item.get("name"), item.get("model")):
            value = item.get("context_length")
            return value if isinstance(value, int) else None
    return None


def _nvidia_gpu() -> str | None:
    tool = shutil.which("nvidia-smi")
    if tool is None:
        return None
    try:
        result = subprocess.run(  # noqa: S603
            [tool, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    first = result.stdout.strip().splitlines()[:1]
    if not first:
        return None
    name, _, memory_mb = first[0].partition(",")
    try:
        return f"{name.strip()} {round(int(memory_mb) / 1024)} GB"
    except ValueError:
        return name.strip()


def _cpu_name() -> str:
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.exists():
        for line in cpuinfo.read_text().splitlines():
            if line.startswith("model name"):
                return line.partition(":")[2].strip()
    return platform.processor() or platform.machine() or "unknown CPU"


def _ram_gb() -> int | None:
    meminfo = Path("/proc/meminfo")
    if not meminfo.exists():
        return None
    for line in meminfo.read_text().splitlines():
        if line.startswith("MemTotal:"):
            return round(int(line.split()[1]) / 1024 / 1024)
    return None


def _progress(prediction: Prediction) -> str:
    seconds = f"{prediction.latency_ms / 1000:.1f} s" if prediction.latency_ms else "-"
    outcome = "ok" if prediction.invoice is not None else f"FAILED ({prediction.error})"
    return f"{prediction.doc_id} {outcome} {seconds}"


def _dataset_size(dataset_dir: Path) -> int:
    return len(list((dataset_dir / "documents").glob("*.pdf")))


def _write_meta(out: Path, meta: RunMeta) -> None:
    meta_path(out).write_text(meta.model_dump_json(indent=2) + "\n")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive number")
    return number


def _money(value: str) -> Decimal:
    try:
        amount = Decimal(value)
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError("must be an amount in USD, like 0.50") from error
    if amount <= 0:
        raise argparse.ArgumentTypeError("must be more than 0")
    return amount


def load_settings(env_file: Path | None, model: str | None) -> LLMSettings:
    if env_file is not None and not env_file.is_file():
        raise RunError(f"no env file at {env_file}")
    env = env_file or Path(".env")
    if model:
        return LLMSettings(_env_file=env, llm_model=model)
    return LLMSettings(_env_file=env)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Extract every document of a dataset version.")
    parser.add_argument("--dataset", required=True, help="dataset version, for example v1")
    parser.add_argument("--out", type=Path, required=True, help="predictions file (.jsonl)")
    parser.add_argument("--env-file", type=Path, help="LLM settings file (default: .env)")
    parser.add_argument("--model", help="model name, instead of LLM_MODEL")
    parser.add_argument("--prompt", default="v1", help="extraction prompt version")
    parser.add_argument("--limit", type=_positive_int, help="only the first N documents")
    parser.add_argument("--max-cost", type=_money, help="stop when this many USD are spent")
    parser.add_argument("--hardware", help="machine description (default: detected if local)")
    args = parser.parse_args(argv)

    try:
        settings = load_settings(args.env_file, args.model)
        prompt = load_prompt("extraction", args.prompt)
    except ValidationError as error:
        parser.exit(2, f"error: LLM settings are incomplete:\n{error}\n")
    except (RunError, FileNotFoundError) as error:
        parser.exit(2, f"error: {error}\n")
    local = is_local(settings.llm_base_url)
    hardware = args.hardware or (detect_hardware() if local else None)

    async def context_probe() -> int | None:
        return await ollama_context_length(settings.llm_base_url, settings.llm_model)

    async def go() -> None:
        provider = create_provider(settings)
        try:
            await run_extraction(
                dataset=args.dataset,
                out=args.out,
                provider=provider,
                settings=settings,
                prompt=prompt,
                prices=load_prices(),
                limit=args.limit,
                max_cost=args.max_cost,
                hardware=hardware,
                context_probe=context_probe if local else None,
            )
        finally:
            await provider.aclose()

    try:
        asyncio.run(go())
    except RunError as error:
        parser.exit(1, f"error: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
