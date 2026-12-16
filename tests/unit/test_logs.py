import json
import logging

from invoiceflow.logs import JsonFormatter


def record(**extra: object) -> logging.LogRecord:
    entry = logging.LogRecord("invoiceflow.test", logging.INFO, __file__, 1, "llm call", None, None)
    entry.__dict__.update(extra)
    return entry


def test_structured_fields_become_json_keys() -> None:
    line = json.loads(JsonFormatter().format(record(fields={"model": "qwen3.5:4b", "attempt": 2})))

    assert line["msg"] == "llm call"
    assert line["model"] == "qwen3.5:4b"
    assert line["attempt"] == 2


def test_fields_cannot_overwrite_the_standard_keys() -> None:
    line = json.loads(JsonFormatter().format(record(fields={"msg": "spoofed", "level": "ERROR"})))

    assert line["msg"] == "llm call"
    assert line["level"] == "INFO"
