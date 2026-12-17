import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from evals.dataset.build import DATASETS
from evals.dataset.models import DocumentTruth
from evals.extract import (
    RunError,
    is_local,
    load_settings,
    meta_path,
    ollama_context_length,
    run_extraction,
    summary,
)
from evals.predictions import Prediction
from evals.run import write_report
from invoiceflow.extraction.schema import Invoice
from invoiceflow.llm.base import LLMError, LLMResponse, LLMTimeoutError, LLMUnavailableError
from invoiceflow.llm.fake import FakeProvider, reply
from invoiceflow.llm.prices import Price
from invoiceflow.prompts import load_prompt
from invoiceflow.settings import LLMSettings

pytestmark = pytest.mark.anyio

PROMPT = load_prompt("extraction", "v1")
PRICES = {"fake-model": Price(Decimal("1.00"), Decimal("2.00"), False, "2026-12-16", "test")}
# 100 input and 50 output tokens per fake reply: $0.0002 per call at these prices.
SETTINGS = LLMSettings(
    llm_base_url="http://localhost:11434/v1",
    llm_model="fake-model",
    _env_file=None,  # type: ignore[call-arg]
)


def truth(doc_id: str) -> DocumentTruth:
    path = DATASETS / "v1" / "documents" / f"{doc_id}.json"
    return DocumentTruth.model_validate_json(path.read_text())


def answer_text(invoice: Invoice) -> str:
    """What a perfect model would answer for this invoice."""

    def number(value: Decimal | None) -> float | None:
        return None if value is None else float(value)

    def day(value: Any) -> str | None:
        return None if value is None else value.isoformat()

    return json.dumps(
        {
            "supplier_name": invoice.supplier_name,
            "supplier_vat_id": invoice.supplier_tax_id,
            "invoice_number": invoice.invoice_number,
            "invoice_date": day(invoice.invoice_date),
            "due_date": day(invoice.due_date),
            "currency": invoice.currency,
            "po_number": invoice.po_number,
            "subtotal_amount": number(invoice.subtotal),
            "tax_amount": number(invoice.tax),
            "total_amount": number(invoice.total),
            "line_items": [
                {
                    "description": item.description,
                    "quantity": number(item.quantity),
                    "unit_price": number(item.unit_price),
                    "amount": number(item.amount),
                }
                for item in invoice.line_items
            ],
        }
    )


def perfect_reply(doc_id: str) -> LLMResponse:
    return reply(answer_text(truth(doc_id).invoice))


DOC_IDS = ["inv-0001", "inv-0002", "inv-0003"]


async def extract(
    tmp_path: Path, replies: list[LLMResponse | LLMError], **kwargs: Any
) -> tuple[Path, FakeProvider, list[str]]:
    out = kwargs.pop("out", tmp_path / "runs" / "fake.jsonl")
    provider = FakeProvider(replies)
    printed: list[str] = []
    options: dict[str, Any] = {
        "limit": 3,
        "hardware": "test machine",
        "prices": PRICES,
        "git_commit": "abc123",
        **kwargs,
    }
    await run_extraction(
        dataset="v1",
        out=out,
        provider=provider,
        settings=SETTINGS,
        prompt=PROMPT,
        echo=printed.append,
        **options,
    )
    return out, provider, printed


def predictions(out: Path) -> list[Prediction]:
    return [Prediction.model_validate_json(line) for line in out.read_text().splitlines()]


def meta(out: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(meta_path(out).read_text())
    return data


async def test_full_run_writes_predictions_that_the_report_accepts(tmp_path: Path) -> None:
    out, _, printed = await extract(tmp_path, [perfect_reply(doc) for doc in DOC_IDS])

    written = predictions(out)
    assert [p.doc_id for p in written] == DOC_IDS
    for prediction in written:
        assert prediction.invoice == truth(prediction.doc_id).invoice
        assert prediction.model == "fake-model"
        assert prediction.prompt_version == "extraction-v1"
        assert prediction.cost_usd == Decimal("0.0002")
        assert (prediction.attempts, prediction.input_tokens, prediction.output_tokens) == (
            1,
            100,
            50,
        )
        assert prediction.error is None

    details = meta(out)
    assert details["finished_at"] is not None
    assert details["hardware"] == "test machine"
    assert details["git_commits"] == ["abc123"]
    assert details["settings"]["documents"] == 3
    assert details["settings"]["temperature"] == 0.0
    assert "documents: 3, extracted: 3, failed: 0" in printed

    markdown, _ = write_report(
        dataset="v1",
        predictions_paths=[out],
        out_dir=tmp_path / "reports",
        git_commit="abc123",
        today="2026-12-16",
    )
    report = markdown.read_text()
    assert "fake-model" in report
    assert "test machine" in report  # hardware comes from the meta file


async def test_stop_error_keeps_what_is_done_and_a_resume_finishes(tmp_path: Path) -> None:
    down = LLMUnavailableError("connection refused")
    with pytest.raises(RunError, match="stopped at inv-0002"):
        await extract(tmp_path, [perfect_reply("inv-0001"), down])
    out = tmp_path / "runs" / "fake.jsonl"
    assert [p.doc_id for p in predictions(out)] == ["inv-0001"]
    assert meta(out)["finished_at"] is None

    _, provider, printed = await extract(
        tmp_path, [perfect_reply("inv-0002"), perfect_reply("inv-0003")], git_commit="def456"
    )

    assert len(provider.calls) == 2  # inv-0001 was not asked again
    assert [p.doc_id for p in predictions(out)] == DOC_IDS
    assert meta(out)["finished_at"] is not None
    assert meta(out)["git_commits"] == ["abc123", "def456"]
    assert "resuming fake.jsonl: 1 done, 2 to go" in printed


async def test_a_finished_run_is_never_overwritten(tmp_path: Path) -> None:
    out, _, _ = await extract(tmp_path, [perfect_reply(doc) for doc in DOC_IDS])
    before = out.read_text()

    with pytest.raises(RunError, match="finished run"):
        await extract(tmp_path, [])
    assert out.read_text() == before


async def test_resume_with_other_settings_is_refused(tmp_path: Path) -> None:
    with pytest.raises(RunError):
        await extract(tmp_path, [perfect_reply("inv-0001"), LLMUnavailableError("down")])

    with pytest.raises(RunError, match=r"settings differ \(documents\)"):
        await extract(tmp_path, [], limit=5)


async def test_a_file_not_made_by_the_runner_is_refused(tmp_path: Path) -> None:
    out = tmp_path / "runs" / "fake.jsonl"
    out.parent.mkdir()
    out.write_text("")

    with pytest.raises(RunError, match=r"has no fake.meta.json"):
        await extract(tmp_path, [])


async def test_provider_error_on_one_document_is_recorded_and_the_run_goes_on(
    tmp_path: Path,
) -> None:
    out, _, printed = await extract(
        tmp_path,
        [
            perfect_reply("inv-0001"),
            LLMTimeoutError("no answer in 180 s"),
            perfect_reply("inv-0003"),
        ],
    )

    failed = predictions(out)[1]
    assert failed.doc_id == "inv-0002"
    assert failed.invoice is None
    assert failed.error == "LLMTimeoutError: no answer in 180 s"
    assert failed.cost_usd is None
    assert predictions(out)[2].invoice is not None
    assert "documents: 3, extracted: 2, failed: 1" in printed


async def test_invalid_answers_are_recorded_with_their_problems(tmp_path: Path) -> None:
    bad = reply('{"supplier_name": "x"}')
    out, _, _ = await extract(
        tmp_path, [perfect_reply("inv-0001"), bad, bad, perfect_reply("inv-0003")]
    )

    failed = predictions(out)[1]
    assert failed.invoice is None
    assert failed.error == "invalid"
    assert failed.attempts == 2
    assert failed.cost_usd == Decimal("0.0004")
    assert "invoice_number: field is missing (use null if it is not on the invoice)" in (
        failed.validation_problems
    )


async def test_max_cost_stops_the_run_before_the_next_document(tmp_path: Path) -> None:
    out, _, printed = await extract(
        tmp_path, [perfect_reply(doc) for doc in DOC_IDS], max_cost=Decimal("0.0003")
    )

    assert len(predictions(out)) == 2  # $0.0004 spent after two, over the limit
    assert meta(out)["finished_at"] is None
    assert any(line.startswith("stopped: spent $0.0004") for line in printed)


async def test_unpriced_model_gets_a_warning(tmp_path: Path) -> None:
    _, _, printed = await extract(tmp_path, [perfect_reply("inv-0001")], limit=1, prices={})

    assert printed[0].startswith("warning: no price for fake-model")


def test_summary_estimates_the_cost_of_a_full_run() -> None:
    done = [
        Prediction(
            doc_id=f"inv-{n:04d}",
            model="m",
            prompt_version="p",
            invoice=None,
            cost_usd=Decimal("0.001"),
            latency_ms=1000.0 * n,
        )
        for n in range(1, 11)
    ]

    lines = summary(done, total_documents=150)

    assert lines[0] == "documents: 10, extracted: 0, failed: 10"
    assert lines[1] == "latency per document: p50 5.0 s, p95 10.0 s"
    assert lines[2] == (
        "cost: $0.0100 for 10 documents, $0.00100 per document, about $0.15 for all 150 (estimate)"
    )


def test_settings_come_from_the_env_file_and_the_model_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("LLM_PROVIDER", "LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY", "LLM_TEMPERATURE"):
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / ".env.hosted"
    env_file.write_text(
        "LLM_PROVIDER=openai\nLLM_BASE_URL=https://api.example.test/v1\nLLM_MODEL=model-a\n"
    )

    assert load_settings(env_file, None).llm_model == "model-a"
    settings = load_settings(env_file, "model-b")
    assert (settings.llm_provider, settings.llm_model) == ("openai", "model-b")
    with pytest.raises(RunError, match="no env file"):
        load_settings(tmp_path / "missing", None)


@pytest.mark.parametrize(
    ("url", "local"),
    [
        ("http://localhost:11434/v1", True),
        ("http://127.0.0.1:11434/v1", True),
        ("http://host.docker.internal:11434/v1", True),
        ("https://api.example.test/v1", False),
    ],
)
def test_hardware_is_detected_only_for_local_servers(url: str, local: bool) -> None:
    assert is_local(url) is local


async def test_server_context_length_is_recorded_and_changes_are_kept(tmp_path: Path) -> None:
    answers = iter([8192, 8192, 4096])

    async def probe() -> int | None:
        return next(answers)

    out, _, _ = await extract(
        tmp_path, [perfect_reply(doc) for doc in DOC_IDS], context_probe=probe
    )

    assert meta(out)["server_context_lengths"] == [8192, 4096]


async def test_ollama_context_length_reads_the_loaded_model() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "http://localhost:11434/api/ps"
        return httpx.Response(
            200,
            json={
                "models": [
                    {"name": "other:1b", "model": "other:1b", "context_length": 2048},
                    {"name": "qwen3.5:4b", "model": "qwen3.5:4b", "context_length": 8192},
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    url = "http://localhost:11434/v1"

    assert await ollama_context_length(url, "qwen3.5:4b", transport) == 8192
    assert await ollama_context_length(url, "qwen3.5:9b", transport) is None


async def test_ollama_context_length_is_none_when_the_server_cannot_tell() -> None:
    not_ollama = httpx.MockTransport(lambda request: httpx.Response(404))
    garbage = httpx.MockTransport(lambda request: httpx.Response(200, text="<html>"))

    assert await ollama_context_length("http://localhost:8000/v1", "m", not_ollama) is None
    assert await ollama_context_length("http://localhost:8000/v1", "m", garbage) is None


async def test_runs_for_the_repo_need_committed_code(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    replies = [perfect_reply("inv-0001")]

    with pytest.raises(RunError, match="uncommitted changes"):
        await extract(tmp_path, replies, limit=1, git_commit="abc123-dirty", runs_dir=runs_dir)
    assert not runs_dir.exists()

    experiment = tmp_path / "temp" / "try.jsonl"
    await extract(
        tmp_path, replies, limit=1, git_commit="abc123-dirty", runs_dir=runs_dir, out=experiment
    )
    assert meta(experiment)["git_commits"] == ["abc123-dirty"]
