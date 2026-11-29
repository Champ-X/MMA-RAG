#!/usr/bin/env python3
"""Dependency-free CLI for the Tessmora HTTP API."""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import math
import mimetypes
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


SCHEMA_VERSION = "1"
DEFAULT_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_TIMEOUT = 360.0
DEFAULT_UPLOAD_TIMEOUT = 1800.0
DEFAULT_INGEST_WAIT_TIMEOUT = 5400.0
PROGRESS_BATCH_SIZE = 1000
ALLOWED_EXTENSIONS = {
    "pdf", "docx", "doc", "pptx", "txt", "md",
    "xlsx", "xls", "csv",
    "jpg", "jpeg", "png", "gif", "webp", "tiff", "tif",
    "mp3", "wav", "m4a", "flac", "aac", "ogg", "wma", "opus",
    "mp4", "avi", "mov", "mkv", "webm", "flv", "wmv", "m4v",
}
SENSITIVE_PARTS = {".ssh", ".aws", ".gnupg", ".kube"}
SENSITIVE_NAMES = {
    ".env", ".env.local", ".env.production", "id_rsa", "id_ed25519",
    "credentials", "credentials.json", "service-account.json",
}

EXIT_USAGE = 2
EXIT_UNAVAILABLE = 3
EXIT_API = 4
EXIT_JOB_FAILED = 5
EXIT_TIMEOUT = 6


class CliError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        exit_code: int = EXIT_API,
        status: Optional[int] = None,
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.status = status
        self.details = details


def _json_object(raw: bytes) -> Dict[str, Any]:
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError):
        value = None
    if not isinstance(value, dict):
        raise CliError("INVALID_RESPONSE", "Expected a JSON object from the Tessmora API")
    return value


def _error_message(payload: Any, fallback: str) -> str:
    if isinstance(payload, dict):
        detail = payload.get("detail") or payload.get("error") or payload.get("message")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
        if isinstance(detail, dict) and isinstance(detail.get("message"), str):
            return detail["message"]
        if isinstance(detail, list):
            messages = []
            for item in detail:
                if isinstance(item, dict) and item.get("msg"):
                    messages.append(str(item["msg"]))
            if messages:
                return "; ".join(messages)
    return fallback


def _http_error(status: int, raw: bytes, token: Optional[str]) -> CliError:
    try:
        body = _json_object(raw)
    except CliError:
        body = None
    message = _error_message(body, f"Tessmora returned HTTP {status}")
    if token and json.dumps(token)[1:-1] in json.dumps(body):
        message = message.replace(token, "[redacted]")
        body = None
    return CliError("API_ERROR", message, status=status, details=body)


class _NoRedirect(HTTPRedirectHandler):
    # An API redirect can change both the destination and the method of a request.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ApiClient:
    def __init__(self, base_url: str, timeout: float, upload_timeout: float, *, token_file: Optional[str] = None) -> None:
        self.base_url = base_url.rstrip("/") + "/"
        try:
            parsed = urlsplit(base_url)
            valid = (parsed.scheme in {"http", "https"} and parsed.hostname and
                     parsed.port != 0 and parsed.username is None and parsed.password is None and
                     not parsed.fragment and not parsed.query and not any(c.isspace() for c in base_url))
        except ValueError:
            valid = False
        if not valid:
            raise CliError("INVALID_BASE_URL", "Use an HTTP(S) API address without credentials, query or fragment",
                           exit_code=EXIT_USAGE)
        self.timeout = timeout
        self.upload_timeout = upload_timeout
        self.batch_progress_supported = True
        try:
            local = ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:
            local = parsed.hostname.rstrip(".") == "localhost"
        self.opener = build_opener(ProxyHandler({}) if local else ProxyHandler(), _NoRedirect())
        self.headers = {"Accept": "application/json", "User-Agent": "mma-rag-codex-cli/1"}
        token = os.getenv("MMA_RAG_API_TOKEN")
        if token_file is not None:
            try:
                token = Path(token_file).expanduser().read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError) as error:
                raise CliError("INVALID_TOKEN", "Could not read the workspace token file", exit_code=EXIT_USAGE) from error
            if not token:
                raise CliError("INVALID_TOKEN", "The workspace token file is empty", exit_code=EXIT_USAGE)
        if token:
            if not token.isascii() or not token.isprintable() or any(c.isspace() for c in token):
                raise CliError("INVALID_TOKEN", "Invalid workspace bearer token", exit_code=EXIT_USAGE)
            self.headers["Authorization"] = f"Bearer {token}"
        self.token = token

    def request_json(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        deadline: Optional[float] = None,
    ) -> Dict[str, Any]:
        data = None
        headers = self.headers.copy()
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(self.base_url + path.lstrip("/"), data=data, headers=headers, method=method)
        return self._send(request, self.timeout, deadline)

    def _send(self, request: Request, timeout: float, deadline: Optional[float] = None) -> Dict[str, Any]:
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0:
                raise TimeoutError
        try:
            with self.opener.open(request, timeout=timeout) as response:
                return _json_object(response.read())
        except HTTPError as error:
            with error:
                raise _http_error(error.code, error.read(), self.token) from error
        except (URLError, OSError, http.client.HTTPException) as error:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError from error
            raise CliError(
                "SERVICE_UNAVAILABLE",
                f"Tessmora is not reachable at {self.base_url.rstrip('/')}",
                exit_code=EXIT_UNAVAILABLE,
                details={"reason": str(error)},
            ) from error

    def upload_files(self, kb_id: str, paths: Sequence[Path]) -> Dict[str, Any]:
        boundary = f"----mma-rag-{uuid.uuid4().hex}"
        field = _form_field(boundary, "kb_id", kb_id)
        parts = [(_file_preamble(boundary, path), path, path.stat().st_size) for path in paths]
        closing = f"--{boundary}--\r\n".encode("ascii")
        length = len(field) + len(closing) + sum(len(preamble) + size + 2 for preamble, _, size in parts)

        def multipart() -> Iterator[bytes]:
            yield field
            for preamble, path, size in parts:
                yield preamble
                with path.open("rb") as stream:
                    remaining = size
                    while remaining:
                        chunk = stream.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise CliError("FILE_CHANGED", f"File size changed during upload: {path.name}")
                        remaining -= len(chunk)
                        yield chunk
                    if stream.read(1):
                        raise CliError("FILE_CHANGED", f"File size changed during upload: {path.name}")
                yield b"\r\n"
            yield closing

        request = Request(urljoin(self.base_url, "api/upload/batch/start"), method="POST", data=multipart(),
                          headers={**self.headers, "Content-Type": f"multipart/form-data; boundary={boundary}",
                                   "Content-Length": str(length)})
        return self._send(request, self.upload_timeout)


def _form_field(boundary: str, name: str, value: str) -> bytes:
    return (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
        f"{value}\r\n"
    ).encode("utf-8")


def _file_preamble(boundary: str, path: Path) -> bytes:
    # Starlette reads the UTF-8 filename parameter, as sent by a browser's FormData.
    name = path.name.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "%0D").replace("\n", "%0A")
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="files"; filename="{name}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8")


def _split_roots(raw: str) -> List[str]:
    if not raw.strip():
        return []
    separators = "," if "," in raw else os.pathsep
    return [part.strip() for part in raw.split(separators) if part.strip()]


def _allowed_roots(explicit_roots: Sequence[str]) -> List[Path]:
    configured = list(explicit_roots)
    configured.extend(_split_roots(os.getenv("MMA_RAG_ALLOWED_ROOTS", "")))
    if not configured:
        home = Path.home()
        configured = [
            str(Path.cwd()),
            str(home / "Desktop"),
            str(home / "Documents"),
            str(home / "Downloads"),
        ]
    roots: List[Path] = []
    for raw in configured:
        try:
            root = Path(raw).expanduser().resolve(strict=False)
        except OSError:
            continue
        if root not in roots:
            roots.append(root)
    return roots


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def validate_upload_path(raw_path: str, roots: Sequence[Path]) -> Path:
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        raise CliError(
            "PATH_NOT_ABSOLUTE",
            "Upload paths must be absolute",
            exit_code=EXIT_USAGE,
            details={"path": raw_path},
        )
    try:
        resolved = path.resolve(strict=True)
    except OSError as error:
        raise CliError(
            "FILE_NOT_FOUND",
            f"Upload file does not exist: {raw_path}",
            exit_code=EXIT_USAGE,
        ) from error
    if not resolved.is_file():
        raise CliError(
            "NOT_A_FILE",
            f"Upload path is not a regular file: {raw_path}",
            exit_code=EXIT_USAGE,
        )
    if not any(_is_relative_to(resolved, root) for root in roots):
        raise CliError(
            "PATH_NOT_ALLOWED",
            "Upload file is outside MMA_RAG_ALLOWED_ROOTS",
            exit_code=EXIT_USAGE,
            details={"path": str(resolved), "allowed_roots": [str(root) for root in roots]},
        )
    lowered_parts = {part.lower() for part in resolved.parts}
    if lowered_parts & SENSITIVE_PARTS or resolved.name.lower() in SENSITIVE_NAMES:
        raise CliError(
            "SENSITIVE_FILE",
            "Refusing to upload a common credential or secret file",
            exit_code=EXIT_USAGE,
            details={"path": str(resolved)},
        )
    extension = resolved.suffix.lower().lstrip(".")
    if extension not in ALLOWED_EXTENSIONS:
        raise CliError(
            "UNSUPPORTED_FILE_TYPE",
            f"Unsupported upload file type: {extension or 'unknown'}",
            exit_code=EXIT_USAGE,
            details={"path": str(resolved)},
        )
    if resolved.stat().st_size <= 0:
        raise CliError(
            "EMPTY_FILE",
            f"Upload file is empty: {resolved}",
            exit_code=EXIT_USAGE,
        )
    return resolved


def _success(command: str, data: Any) -> Dict[str, Any]:
    return {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "command": command,
        "data": data,
    }


def _failure(command: str, error: CliError) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "ok": False,
        "schema_version": SCHEMA_VERSION,
        "command": command,
        "error": {
            "code": error.code,
            "message": error.message,
        },
    }
    if error.status is not None:
        payload["error"]["http_status"] = error.status
    if error.details is not None:
        payload["error"]["details"] = error.details
    return payload


def _upload_receipt(payload: Dict[str, Any], expected: int) -> Dict[str, Any]:
    results = payload.get("results")
    if not isinstance(results, list) or not all(isinstance(item, dict) for item in results):
        raise CliError("INVALID_RESPONSE", "Missing per-file ingestion receipts")
    accepted = [item["processing_id"] for item in results if item.get("processing_id")
                and item.get("status") in {"queued", "processing", "completed"}]
    receipt = {**payload, "processing_ids": accepted}
    if any(item.get("status") == "failed" for item in results):
        raise CliError("INGESTION_FAILED", "One or more files could not be queued",
                       exit_code=EXIT_JOB_FAILED, details=receipt)
    if len(results) != expected or len(accepted) != expected:
        raise CliError("INVALID_RESPONSE", "Missing ingestion receipts or processing IDs", details=receipt)
    return receipt


def _compact_knowledge_base(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    allowed = ("id", "name", "description", "created_at", "updated_at", "stats")
    return {key: item.get(key) for key in allowed if key in item}


def _compact_knowledge_base_payload(payload: Any) -> Any:
    if not isinstance(payload, dict):
        return payload
    if isinstance(payload.get("knowledge_bases"), list):
        return {
            "knowledge_bases": [
                _compact_knowledge_base(item) for item in payload["knowledge_bases"]
            ]
        }
    return _compact_knowledge_base(payload)


def _compact_file(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    allowed = (
        "id", "file_id", "name", "filename", "file_name", "file_path", "type",
        "file_type", "size", "status", "processing_id", "stage", "progress",
        "message", "error", "error_code", "retryable", "retry_supported", "retry_count", "recovery_hint",
        "storage_persisted", "source_staged", "date", "created_at", "updated_at",
    )
    compact = {key: item.get(key) for key in allowed if key in item}
    return compact


def _compact_file_payload(payload: Any) -> Any:
    if not isinstance(payload, dict) or not isinstance(payload.get("files"), list):
        return payload
    return {"files": [_compact_file(item) for item in payload["files"]]}


def _compact_citation(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    compact = {
        key: item.get(key)
        for key in (
            "id", "type", "file_name", "content", "score", "source", "source_id", "pi_run_id",
            "attachment_id", "kb_id", "file_id", "file_path", "chunk_id", "chunk_index",
            "page_number", "page_end", "start_sec", "end_sec",
        )
        if key in item
    }
    metadata = item.get("metadata")
    if isinstance(metadata, dict):
        safe_metadata_keys = (
            "kb_id", "file_id", "chunk_id", "chunk_index", "page", "page_number", "page_end",
            "start_sec", "end_sec", "start_time", "end_time",
            "shot_start_time", "shot_end_time", "scene_start_time", "scene_end_time",
        )
        safe_metadata = {
            key: metadata.get(key) for key in safe_metadata_keys if key in metadata
        }
        if safe_metadata:
            compact["metadata"] = safe_metadata
    media = item.get("media_info")
    if isinstance(media, dict):
        location = {key: media[key] for key in ("page", "page_number", "page_end", "start_sec", "end_sec")
                    if key in media}
        if location:
            compact["media_info"] = location
    return compact


def _compact_answer_payload(payload: Any) -> Any:
    if isinstance(payload, dict) and payload.get("success") is False:
        raise CliError("API_ERROR", _error_message(payload, "Tessmora could not generate an answer"))
    if not isinstance(payload, dict) or not isinstance(payload.get("message", payload.get("answer")), str):
        raise CliError("INVALID_RESPONSE", "Missing chat answer")
    metadata = payload.get("metadata")
    safe_metadata = {}
    if isinstance(metadata, dict):
        safe_metadata = {
            key: metadata.get(key)
            for key in (
                "query", "intent_type", "processing_time", "chunks_used",
                "images_used", "tokens_used", "model_used", "agent",
                "agent_selection",
            )
            if key in metadata
        }
    compact = {
        "success": bool(payload.get("success", True)),
        "session_id": payload.get("sessionId") or payload.get("session_id"),
        "answer": payload.get("message") or payload.get("answer") or "",
        "citations": [
            _compact_citation(item) for item in (payload.get("citations") or [])
        ],
    }
    if safe_metadata:
        compact["metadata"] = safe_metadata
    return compact


def _get_statuses(client: ApiClient, ids: Sequence[str], deadline: Optional[float] = None) -> List[Dict[str, Any]]:
    unique = list(dict.fromkeys(ids))
    by_id = {}
    for offset in range(0, len(unique), PROGRESS_BATCH_SIZE):
        batch = unique[offset:offset + PROGRESS_BATCH_SIZE]
        if client.batch_progress_supported:
            try:
                payload = client.request_json("POST", "api/upload/progress/batch",
                                              {"processing_ids": batch}, deadline=deadline)
            except CliError as error:
                if error.status not in (404, 405):
                    raise
                client.batch_progress_supported = False
            else:
                rows = payload.get("statuses")
                if not isinstance(rows, list) or any(
                    not isinstance(row, dict) or not isinstance(row.get("processing_id"), str)
                    or not row.get("status") for row in rows
                ):
                    raise CliError("INVALID_RESPONSE", "Invalid batch progress response")
                indexed = {row["processing_id"]: row for row in rows}
                if len(rows) != len(batch) or indexed.keys() != set(batch):
                    raise CliError("INVALID_RESPONSE", "Batch progress did not cover the requested jobs")
                by_id.update(indexed)
                continue
        # Older Tessmora versions expose only the per-job endpoint.
        for job in batch:
            try:
                row = client.request_json("GET", f"api/upload/progress/{quote(job, safe='')}", deadline=deadline)
            except CliError as error:
                if error.status != 404:
                    raise
                row = {"status": "not_found"}
            if not row.get("status") or row.get("processing_id", job) != job:
                raise CliError("INVALID_RESPONSE", "Invalid job progress response")
            by_id[job] = {**row, "processing_id": job}
    return [by_id[job] for job in ids]


def _wait_for_ingestion(client: ApiClient, args: argparse.Namespace) -> Dict[str, Any]:
    deadline = time.monotonic() + args.wait_timeout
    pending = list(dict.fromkeys(args.processing_ids))
    latest: Dict[str, Any] = {}
    statuses = []
    while pending and time.monotonic() < deadline:
        try:
            rows = _get_statuses(client, pending, deadline)
        except TimeoutError:
            break
        latest.update((row["processing_id"], row) for row in rows)
        statuses = [latest[job] for job in args.processing_ids]
        states = {row["processing_id"]: str(row["status"]).strip().lower() for row in rows}
        if "error" in states.values():
            raise CliError("PROGRESS_UNAVAILABLE", "Could not read ingestion progress",
                           details={"statuses": statuses})
        if {"failed", "cancelled", "deleted", "not_found"}.intersection(states.values()):
            raise CliError("INGESTION_FAILED", "One or more ingestion jobs failed or are unavailable",
                           exit_code=EXIT_JOB_FAILED, details={"statuses": statuses})
        pending = [job for job, status in states.items() if status != "completed"]
        if not pending:
            return {"statuses": statuses}
        time.sleep(max(0, min(args.poll_interval, deadline - time.monotonic())))
    raise CliError("INGESTION_TIMEOUT", "Timed out waiting for ingestion jobs",
                   exit_code=EXIT_TIMEOUT, details={"statuses": statuses, "timeout": args.wait_timeout})


def _query_scope(args: argparse.Namespace) -> Tuple[List[str], List[Dict[str, str]]]:
    kbs = list(dict.fromkeys(args.kb_ids))
    pairs = [tuple(pair) for pair in getattr(args, "selected_files", ())]
    if args.file_ids and len(kbs) != 1:
        raise CliError("INVALID_FILE_SCOPE", "--file-id requires exactly one --kb-id", exit_code=EXIT_USAGE)
    pairs.extend((kbs[0], file_id) for file_id in args.file_ids)
    if kbs and any(kb not in kbs for kb, _ in pairs):
        raise CliError("INVALID_FILE_SCOPE", "Selected file is outside the named knowledge bases", exit_code=EXIT_USAGE)
    return kbs, [{"kb_id": kb, "file_id": file_id} for kb, file_id in dict.fromkeys(pairs)]


def _compact_pi_run(run: Dict[str, Any], *, summary: bool = False) -> Dict[str, Any]:
    if not isinstance(run, dict) or not run.get("id") or not run.get("status"):
        raise CliError("INVALID_RESPONSE", "Missing Pi run ID or status")
    result = {key: run[key] for key in ("id", "session_id", "status", "seq", "created_at", "updated_at")
              if key in run}
    request = run.get("request") or {}
    if "client_request_id" in request:
        result["client_request_id"] = request["client_request_id"]
    config = run.get("config") or {}
    result.update({key: config[key] for key in ("runtime", "model") if key in config})
    if summary:
        return result
    state = run.get("state") or {}
    result.update({key: state[key] for key in (
        "answer", "question", "options", "outcome", "limitations", "code", "message", "runtime_paused",
    ) if key in state})
    if "citations" in state:
        result["citations"] = [_compact_citation(row) for row in state["citations"]]
    return result


def _pi(args: argparse.Namespace, client: ApiClient) -> Dict[str, Any]:
    action = args.pi_command
    if action == "config":
        return client.request_json("GET", "api/pi/config")
    if action == "list":
        result = client.request_json("GET", "api/pi/runs?session_id=" + quote(args.session_id, safe=""))
        return {"runs": [_compact_pi_run(row, summary=True) for row in result["runs"]]}
    if action == "start":
        kbs, files = _query_scope(args)
        body = {"protocol_version": 1, "client_request_id": args.request_id, "session_id": args.session_id,
                "message": args.query, "knowledge_base_ids": kbs, "selected_files": files}
        if args.language:
            body["language"] = args.language
        if args.model:
            body["model"] = args.model
        return _compact_pi_run(client.request_json("POST", "api/pi/runs", body))
    path = "api/pi/runs/" + quote(args.run_id, safe="")
    if action == "input":
        body = {"request_id": args.request_id, "mode": args.mode, "message": args.message}
        result = client.request_json("POST", path + "/inputs", body)
        return {"run": _compact_pi_run(result["run"]), "input": result["input"]}
    if action == "evidence":
        result = client.request_json("GET", path + "/evidence")
        fields = ("id", "source", "source_id", "modality", "file_name", "content", "version", "observation", "locator")
        observations = []
        for row in result["evidence"]:
            item = {key: row[key] for key in fields if key in row}
            provenance = row.get("provenance") or {}
            item["provenance"] = {key: provenance[key] for key in (
                "kb_id", "file_id", "source_version", "record_version", "truncated", "parent_document",
                "text_origin", "content_types",
            ) if key in provenance}
            observations.append(item)
        return {"evidence": observations}
    if action == "cancel":
        return _compact_pi_run(client.request_json("POST", path + "/cancel"))
    return _compact_pi_run(client.request_json("GET", path))


def execute(args: argparse.Namespace, client: ApiClient) -> Tuple[str, Any]:
    if args.command == "health":
        result = client.request_json("GET", "health")
        if result.get("status") not in ("ok", "healthy"):
            raise CliError("UNHEALTHY", "The API did not report a healthy Tessmora service")
        return "health", result

    if args.command == "kb":
        if args.kb_command == "list":
            return "kb.list", _compact_knowledge_base_payload(
                client.request_json("GET", "api/knowledge/")
            )
        if args.kb_command == "show":
            return "kb.show", _compact_knowledge_base_payload(
                client.request_json(
                    "GET", f"api/knowledge/{quote(args.kb_id, safe='')}"
                )
            )
        if args.kb_command == "create":
            return "kb.create", _compact_knowledge_base_payload(
                client.request_json(
                    "POST",
                    "api/knowledge/",
                    {"name": args.name, "description": args.description or ""},
                )
            )

    if args.command == "file" and args.file_command == "list":
        return "file.list", _compact_file_payload(
            client.request_json(
                "GET", f"api/knowledge/{quote(args.kb_id, safe='')}/files"
            )
        )

    if args.command == "ingest":
        if args.ingest_command == "files":
            roots = _allowed_roots(args.allow_root)
            paths = [validate_upload_path(raw, roots) for raw in args.paths]
            return "ingest.files", _upload_receipt(client.upload_files(args.kb_id, paths), len(paths))
        if args.ingest_command == "status":
            return "ingest.status", {
                "statuses": _get_statuses(client, args.processing_ids)
            }
        if args.ingest_command == "wait":
            return "ingest.wait", _wait_for_ingestion(client, args)
        if args.ingest_command in ("retry", "cancel"):
            action = args.ingest_command
            path = f"api/upload/{action}/{quote(args.processing_id, safe='')}"
            if action == "retry" and args.confirm_provider_retry:
                path += "?confirm_provider_retry=true"
            receipt = client.request_json("POST", path)
            if receipt.get("processing_id") != args.processing_id or not receipt.get("status"):
                raise CliError("INVALID_RESPONSE", "Missing or mismatched ingestion job receipt")
            return f"ingest.{action}", _compact_file(receipt)

    if args.command == "search":
        kbs, selected = _query_scope(args)
        explicit_files = getattr(args, "selected_files", ())
        payload = {
            "query": args.query,
            "knowledge_base_ids": kbs,
            "file_ids": [] if explicit_files else args.file_ids,
            "modalities": args.modalities,
            "top_k": args.top_k,
        }
        if explicit_files:
            payload["selected_files"] = selected
        if getattr(args, "language", None):
            payload["language"] = args.language
        return "search", client.request_json("POST", "api/v1/retrieval/search", payload)

    if args.command == "ask":
        kbs, selected_files = _query_scope(args)
        payload = {
            "message": args.query,
            "knowledgeBaseIds": kbs,
            "selectedFiles": selected_files,
            "referenceFiles": [],
            "agentMode": args.agent_mode,
        }
        if getattr(args, "language", None):
            payload["language"] = args.language
        if args.session_id:
            payload["sessionId"] = args.session_id
        return "ask", _compact_answer_payload(
            client.request_json("POST", "api/chat/message", payload)
        )

    if args.command == "pi":
        return f"pi.{args.pi_command}", _pi(args, client)

    raise CliError("INVALID_COMMAND", "Unsupported command", exit_code=EXIT_USAGE)


def _positive_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be finite and greater than zero")
    return parsed


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise CliError("INVALID_ARGUMENTS", message, exit_code=EXIT_USAGE)


def _nonblank(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("must not be blank")
    return value


def _query_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--query", type=_nonblank, required=True)
    parser.add_argument("--kb-id", dest="kb_ids", action="append", type=_nonblank, default=[])
    parser.add_argument("--file-id", dest="file_ids", action="append", type=_nonblank, default=[])
    parser.add_argument("--selected-file", dest="selected_files", nargs=2, action="append", type=_nonblank,
                        metavar=("KB_ID", "FILE_ID"), default=[], help="select a file by KB and file ID (repeatable)")
    parser.add_argument("--language", choices=("zh-CN", "en-US"), help="prompt language")


def build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(prog="mma-rag", description="Query and manage a running Tessmora knowledge workspace")
    parser.add_argument(
        "--base-url",
        default=os.getenv("MMA_RAG_BASE_URL", DEFAULT_BASE_URL),
        help="MMA-RAG API base URL",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=os.getenv("MMA_RAG_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT)),
        help="ordinary HTTP timeout in seconds",
    )
    parser.add_argument(
        "--upload-timeout",
        type=_positive_float,
        default=os.getenv("MMA_RAG_UPLOAD_TIMEOUT_SECONDS", str(DEFAULT_UPLOAD_TIMEOUT)),
        help="upload HTTP timeout in seconds",
    )
    parser.add_argument("--pretty", action="store_true", help="pretty-print JSON")
    parser.add_argument("--token-file", help="read the workspace bearer token from this file")
    parser.add_argument(
        "--allow-root",
        action="append",
        default=[],
        help="additional allowed upload root; repeat as needed",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("health", help="check the local service")

    kb = commands.add_parser("kb", help="manage knowledge bases")
    kb_commands = kb.add_subparsers(dest="kb_command", required=True)
    kb_commands.add_parser("list", help="list knowledge bases")
    kb_show = kb_commands.add_parser("show", help="show a knowledge base")
    kb_show.add_argument("--kb-id", required=True)
    kb_create = kb_commands.add_parser("create", help="create a knowledge base")
    kb_create.add_argument("--name", required=True)
    kb_create.add_argument("--description")

    file_parser = commands.add_parser("file", help="inspect indexed files")
    file_commands = file_parser.add_subparsers(dest="file_command", required=True)
    file_list = file_commands.add_parser("list", help="list files in a knowledge base")
    file_list.add_argument("--kb-id", required=True)

    ingest = commands.add_parser("ingest", help="submit and inspect ingestion jobs")
    ingest_commands = ingest.add_subparsers(dest="ingest_command", required=True)
    ingest_files = ingest_commands.add_parser("files", help="upload one or more local files")
    ingest_files.add_argument("--kb-id", required=True)
    ingest_files.add_argument("--path", dest="paths", action="append", required=True)
    ingest_status = ingest_commands.add_parser("status", help="get ingestion status")
    ingest_status.add_argument(
        "--processing-id", dest="processing_ids", action="append", required=True
    )
    ingest_wait = ingest_commands.add_parser("wait", help="wait for ingestion completion")
    ingest_wait.add_argument(
        "--processing-id", dest="processing_ids", action="append", required=True
    )
    ingest_wait.add_argument(
        "--timeout",
        dest="wait_timeout",
        type=_positive_float,
        default=DEFAULT_INGEST_WAIT_TIMEOUT,
    )
    ingest_wait.add_argument("--poll-interval", type=_positive_float, default=2.0)
    retry = ingest_commands.add_parser("retry", help="requeue an eligible job from its saved source")
    retry.add_argument("--processing-id", type=_nonblank, required=True)
    retry.add_argument("--confirm-provider-retry", action="store_true",
                       help="allow repeating a desktop provider call whose outcome is unknown")
    cancel = ingest_commands.add_parser("cancel", help="request cancellation of a desktop ingestion job")
    cancel.add_argument("--processing-id", type=_nonblank, required=True)

    search = commands.add_parser("search", help="retrieve compact multimodal evidence")
    _query_arguments(search)
    search.add_argument(
        "--modality",
        dest="modalities",
        action="append",
        choices=("doc", "image", "audio", "video"),
        default=[],
    )
    search.add_argument("--top-k", type=int, default=8, choices=range(1, 51))

    ask = commands.add_parser("ask", help="retrieve and generate a grounded answer")
    _query_arguments(ask)
    ask.add_argument("--session-id")
    ask.add_argument(
        "--agent-mode",
        choices=("direct", "auto", "agent"),
        default="auto",
    )
    pi = commands.add_parser("pi", help="run or inspect independent Pi research")
    pi_commands = pi.add_subparsers(dest="pi_command", required=True)
    pi_commands.add_parser("config", help="inspect the available Pi runtime and models")
    start = pi_commands.add_parser("start", help="submit a research run")
    _query_arguments(start)
    start.add_argument("--session-id", type=_nonblank, required=True)
    start.add_argument("--request-id", required=True, help="stable ID for retries, at least 8 characters")
    start.add_argument("--model", help="a model returned by pi config")
    pi_commands.add_parser("list", help="list runs in a session").add_argument("--session-id", type=_nonblank, required=True)
    for name, help_text in (("status", "read status, answer or clarification"), ("evidence", "read observed evidence"),
                            ("cancel", "request cancellation")):
        pi_commands.add_parser(name, help=help_text).add_argument("--run-id", type=_nonblank, required=True)
    pi_input = pi_commands.add_parser("input", help="steer a durable run or reply to a clarification")
    pi_input.add_argument("--run-id", type=_nonblank, required=True)
    pi_input.add_argument("--mode", required=True, choices=("steer", "reply"))
    pi_input.add_argument("--message", type=_nonblank, required=True)
    pi_input.add_argument("--request-id", required=True, help="stable ID for retries, 8 to 200 characters")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    command = "unknown"
    pretty = False
    try:
        args = build_parser().parse_args(argv)
        pretty = args.pretty
        command = args.command
        subcommand = getattr(args, f"{command}_command", None)
        if subcommand:
            command = f"{command}.{subcommand}"
        client = ApiClient(args.base_url, args.timeout, args.upload_timeout, token_file=args.token_file)
        command, data = execute(args, client)
        output = _success(command, data)
        exit_code = 0
    except CliError as error:
        output = _failure(command, error)
        exit_code = error.exit_code
    except Exception as error:  # keep stdout machine-readable even for unexpected failures
        wrapped = CliError(
            "INTERNAL_ERROR",
            str(error) or type(error).__name__,
            details={"type": type(error).__name__},
        )
        output = _failure(command, wrapped)
        exit_code = wrapped.exit_code

    json.dump(
        output,
        sys.stdout,
        ensure_ascii=False,
        indent=2 if pretty else None,
        separators=None if pretty else (",", ":"),
    )
    sys.stdout.write("\n")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
