"""Protocol v2 message bodies. The published schema is the check."""

import hashlib
import json
from pathlib import Path

PROTOCOL_VERSION = 2

_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = _ROOT / "schema" / "v1.schema.json"
MANIFEST_PATH = _ROOT / "schema" / "manifest-tabular.json"


def load_schema():
    return json.loads(SCHEMA_PATH.read_text())


def validator():
    import jsonschema
    from jsonschema import Draft202012Validator

    return Draft202012Validator(
        load_schema(), format_checker=jsonschema.FormatChecker()
    )


def manifest_sha256(path: Path | None = None) -> str:
    raw = (path or MANIFEST_PATH).read_bytes()
    return hashlib.sha256(raw).hexdigest()


def protocol_only() -> dict:
    """Version-only requests for heartbeat, renewal and session close."""
    return {"protocol_version": PROTOCOL_VERSION}


def hello_request(worker_id: str, manifest_sha: str, free_slots: int) -> dict:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "worker_id": worker_id,
        "manifest_sha256": manifest_sha,
        "free_slots": free_slots,
    }


def pull_request(pull_request_id: str, free_slots: int, wait_seconds: int) -> dict:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "pull_request_id": pull_request_id,
        "free_slots": free_slots,
        "wait_seconds": wait_seconds,
    }


def progress_request(percent: int) -> dict:
    return {"protocol_version": PROTOCOL_VERSION, "percent": percent}


MIME = {
    "csv": "text/csv",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "json": "application/json",
    "parquet": "application/vnd.apache.parquet",
}


def complete_request(data: bytes, target: str) -> dict:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "artifacts": [
            {
                "role": "primary",
                "ordinal": 0,
                "format": target,
                "byte_size": len(data),
                "content_type": MIME[target],
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        ],
    }


def stopped_request(reason: str) -> dict:
    return {"protocol_version": PROTOCOL_VERSION, "reason": reason}


def fail_request(engine_code: str, message: str) -> dict:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "engine_code": engine_code,
        "message": message,
    }


def dumps(body: dict) -> bytes:
    return json.dumps(body, separators=(",", ":")).encode()
