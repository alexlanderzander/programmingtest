#!/usr/bin/env python3
"""Generic launcher for a private job on a public, ephemeral runner.

Only this launcher and its workflow belong in the public repository. Job input,
child output and result archives use an authenticated private broker. No child
output is copied to the public job console, summaries, artifacts or cache.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile


AUDIENCE = "private-native-ci"
USER_AGENT = "NativeCI/1.0"
MAX_SOURCE = 25 * 1024 ** 2
MAX_INPUT_ARTIFACT = 128 * 1024 ** 2
MAX_EXPANDED_SOURCE = 256 * 1024 ** 2
MAX_RESULT = 256 * 1024 ** 2
MAX_RESULT_INPUT = 512 * 1024 ** 2
CHUNK_SIZE = 4 * 1024 ** 2
MAX_PARTS = 64
MAX_FILES = 20_000
POST_RETRY_SECONDS = 90
HEX = re.compile(r"[a-f0-9]{64}")
ENTRYPOINT = "ci-entrypoint.py"
ARTIFACT_DESCRIPTOR = "private-artifact-input.json"
ARTIFACT_TRANSPORT = "private-artifact-transport.json"
ARTIFACT_IDENTITY = "private-artifact-identity.json"
MAX_TRANSPORT_DESCRIPTOR = 64 * 1024
MAX_ARTIFACT_IDENTITY = 8 * 1024 ** 2
MAX_EXPANDED_ARTIFACT = 320 * 1024 ** 2
MAX_EXPANDED_REGULAR_ARTIFACT = 512 * 1024 ** 2
REGULAR_ARTIFACT_KIND = "private-atlas-native-regular-simulator-build"
SIMULATOR_FINALIZER = "ATLAS_PRIVATE_SIMULATOR_FINALIZER"
MAX_ARTIFACT_FILES = 12_000
RETAINED_MEMBER = "native/native-audit-app.zip"
PHASE_FILE = "public-phase.json"
PRIVATE_PHASES = frozenset({"toolchain", "project-generation", "dependency-resolution", "compile",
    "code-integrity", "unit-tests", "result-readback", "preboot-fixture", "simulator-boot",
    "simulator-readiness", "simulator-install", "app-start", "native-observation", "cleanup"})
LAUNCHER_PHASES = frozenset({"source-transfer", "source-integrity", "artifact-restore", "private-execution",
    "phase-unavailable", "result-packaging", "result-upload", "simulator-cleanup"})
PHASE_EVENTS = frozenset({"started", "finished", "failed"})
PUBLIC_CLAIMS = ("iss", "aud", "iat", "exp", "nbf", "repository_id", "repository", "ref",
                 "sub", "workflow_ref", "workflow_sha", "run_id", "run_attempt", "actor_id",
                 "event_name")
PUBLIC_JOSE_FIELDS = ("alg", "typ", "kid")
PUBLIC_WORKER_ERRORS = {
    "invalid_json", "body_too_large", "invalid_token", "unauthorized", "identity_unavailable",
    "unknown_signing_key", "run_not_allowed", "job_pending", "not_found",
    "invalid_job_configuration", "job_expired", "source_pending", "source_part_length_mismatch",
    "source_part_integrity_mismatch", "invalid_part", "missing_body", "job_already_completed",
    "part_already_stored", "part_length_mismatch", "part_upload_failed", "part_digest_mismatch",
    "invalid_manifest", "parts_not_ready", "already_completed", "results_pending",
    "method_not_allowed", "job_expiring", "request_failed", "internal_error",
}


class PrivateJobError(Exception):
    """Errors are intentionally not rendered on the public console."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


def remaining_timeout(deadline, maximum):
    if deadline is None:
        return maximum
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise PrivateJobError("Private transfer deadline")
    return min(maximum, remaining)


def public_diagnostic_value(value):
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value[:512]
    if isinstance(value, (int, float)) and math.isfinite(value) and abs(value) < 10 ** 16:
        return value
    if isinstance(value, list) and len(value) <= 8 and all(isinstance(item, str) for item in value):
        return [item[:512] for item in value]
    return "unsupported-value"


def public_token_fields(token: str, segment: int, fields: tuple[str, ...]) -> dict:
    parts = token.split(".")
    if len(parts) != 3 or len(parts[segment]) > 48 * 1024 or not re.fullmatch(r"[A-Za-z0-9_-]+", parts[segment]):
        raise PrivateJobError("Invalid diagnostic identity")
    payload = base64.urlsafe_b64decode(parts[segment] + "=" * (-len(parts[segment]) % 4))
    if len(payload) > 32 * 1024:
        raise PrivateJobError("Diagnostic identity limit")
    values = json.loads(payload)
    if not isinstance(values, dict):
        raise PrivateJobError("Invalid diagnostic identity")
    return {name: {"type": type(values[name]).__name__, "value": public_diagnostic_value(values[name])}
            if name in values else {"type": "missing", "value": None} for name in fields}


def public_claims(token: str) -> dict:
    """Decode only diagnostic identity fields, never token/header/signature.

    This is not signature verification; the broker remains the auth verifier.
    JSON encoding prevents workflow-command or newline injection into logs.
    """
    return public_token_fields(token, 1, PUBLIC_CLAIMS)


def diagnostic_failure(stage: str, error: BaseException) -> dict:
    if isinstance(error, urllib.error.HTTPError):
        kind = "HTTPError"
    elif isinstance(error, urllib.error.URLError):
        kind = "URLError"
    elif isinstance(error, TimeoutError):
        kind = "TimeoutError"
    elif isinstance(error, (ValueError, json.JSONDecodeError, PrivateJobError)):
        kind = "InvalidContext"
    else:
        kind = "UnexpectedError"
    result = {"stage": stage, "type": kind}
    if isinstance(error, urllib.error.HTTPError) and 100 <= error.code <= 599:
        result["http_status"] = error.code
    return result



RETAINED_DIAGNOSTIC_STAGES = frozenset({
    "source-request", "source-response-identity", "source-output-open", "source-archive-length", "source-archive-integrity",
    "artifact-request", "artifact-response-identity", "artifact-output-open",
    "artifact-part-length", "artifact-part-integrity", "artifact-archive-length", "artifact-archive-integrity",
})
RETAINED_WORKER_ERRORS = frozenset({
    "invalid_json", "body_too_large", "invalid_token", "unauthorized", "identity_unavailable",
    "unknown_signing_key", "run_not_allowed", "job_pending", "not_found", "job_expired",
    "invalid_job_configuration", "job_expiring", "internal_error", "artifact_pending",
    "artifact_not_configured", "result_storage_unavailable", "invalid_artifact_transport", "source_pending",
    "source_part_length_mismatch", "source_part_integrity_mismatch",
})
RETAINED_FAILURE_CATEGORIES = frozenset({"http", "transport", "timeout", "invalid-response", "integrity", "output", "deadline"})


def retained_correlation(headers):
    """Only opaque, bounded IDs from named headers; never a URL or error body."""
    headers = headers or {}
    ray = headers.get("CF-Ray")
    if isinstance(ray, str) and re.fullmatch(r"[a-fA-F0-9]{16}(?:-[A-Za-z]{3})?", ray):
        return {"cf_ray": ray}
    return {}


def retained_failure_diagnostic(stage, error, http_status=None):
    """Private fixed-value evidence only; never read an HTTP error body."""
    value = {"stage": stage if isinstance(stage, str) and stage in RETAINED_DIAGNOSTIC_STAGES else "artifact-request"}
    if type(http_status) is int and 100 <= http_status <= 599:
        value["http_status"] = http_status
    if isinstance(error, urllib.error.HTTPError):
        if type(error.code) is int and 100 <= error.code <= 599:
            value["http_status"] = error.code
        reported = (error.headers or {}).get("X-Private-CI-Error")
        if isinstance(reported, str) and reported in RETAINED_WORKER_ERRORS:
            value["worker_error"] = reported
        if value["stage"].startswith("source-"):
            value.update(retained_correlation(error.headers))
    return value


def public_token_endpoint(broker):
    try:
        endpoint = getattr(broker, "environment", {}).get("ACTIONS_ID_TOKEN_REQUEST_URL", "")
        parsed = urllib.parse.urlsplit(endpoint)
        host = parsed.hostname or ""
        if parsed.scheme in {"https", "http"} and re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
            return {"scheme": parsed.scheme, "host": host}
    except BaseException:
        pass
    return None


def token_failure(broker, error):
    value = diagnostic_failure("oidc-token", error)
    endpoint = public_token_endpoint(broker)
    if endpoint is not None:
        value["endpoint"] = endpoint
    print(json.dumps(value, sort_keys=True))


def public_worker_error(error):
    code = "unavailable"
    reported = (error.headers or {}).get("X-Private-CI-Error")
    if reported in PUBLIC_WORKER_ERRORS:
        return reported
    try:
        payload = error.read(2048)
        value = json.loads(payload).get("error")
        if value in PUBLIC_WORKER_ERRORS:
            code = value
    except BaseException:
        pass
    return code


def verify_access(broker, *, wait_seconds=180) -> int:
    """Public-safe auth preflight. Never fetch, execute or upload source."""
    try:
        deadline = time.monotonic() + wait_seconds
        token = broker.token(deadline=deadline if wait_seconds else None)
    except BaseException as error:
        token_failure(broker, error)
        return 1
    try:
        claims = public_claims(token)
        jose = public_token_fields(token, 0, PUBLIC_JOSE_FIELDS)
    except BaseException as error:
        print(json.dumps(diagnostic_failure("oidc-claims", error), sort_keys=True))
        return 1
    print(json.dumps({"stage": "oidc-claims", "claims": claims, "jose_header": jose}, sort_keys=True, ensure_ascii=True))
    while True:
        request = urllib.request.Request(broker.base + "/source", method="HEAD",
            headers={"Authorization": "Bearer " + token, "User-Agent": USER_AGENT})
        try:
            with broker.opener.open(request, timeout=remaining_timeout(deadline, 30) if wait_seconds else 30) as response:
                status = response.status
                if status == 200:
                    broker.observe_result_limit(response.headers)
                # Never consume source bytes, including on a bad upstream.
            print(json.dumps({"stage": "source-head", "http_status": status}, sort_keys=True))
            return 0 if status == 200 else 1
        except urllib.error.HTTPError as error:
            result = diagnostic_failure("source-head", error)
            result["worker_error"] = public_worker_error(error)
            remaining = deadline - time.monotonic()
            if error.code not in {403, 409, 503} or remaining <= 0:
                print(json.dumps(result, sort_keys=True))
                return 1
        except BaseException as error:
            print(json.dumps(diagnostic_failure("source-head", error), sort_keys=True))
            return 1
        time.sleep(min(3, remaining))
        if time.monotonic() >= deadline:
            print(json.dumps(result, sort_keys=True))
            return 1
        try:
            token = broker.token(deadline=deadline)
        except BaseException as error:
            token_failure(broker, error)
            return 1


def verify_source(broker, expected_sha256: str, temporary_root: Path) -> int:
    """Read authenticated source privately to verify the transfer, never unpack it."""
    count = 0
    try:
        with tempfile.TemporaryDirectory(prefix="private-source-verification-", dir=temporary_root) as name:
            directory = Path(name)
            directory.chmod(0o700)
            path = directory / "source.zip"
            try:
                broker.download(path, expected_sha256)
                count = path.stat().st_size
            except BaseException:
                count = path.stat().st_size if path.is_file() else 0
                raise
    except BaseException as error:
        # Only a fixed diagnostic enum is public. Never render exception text,
        # filenames, archive contents, response bodies, headers or token values.
        known = {"Invalid source size": "invalid_source_size",
                 "Source identity mismatch": "source_identity_mismatch",
                 "Source integrity failure": "source_integrity_mismatch",
                 "Source size limit": "source_size_limit",
                 "Private source unavailable": "source_unavailable"}
        code = known.get(str(error), "source_verification_failed") if isinstance(error, PrivateJobError) else "source_verification_failed"
        print(json.dumps({"stage": "source-integrity", "source_hash_matches": False,
                          "byte_count": count, "error": code}, sort_keys=True))
        return 1
    print(json.dumps({"stage": "source-integrity", "source_hash_matches": True,
                      "byte_count": count}, sort_keys=True))
    return 0


def private_environment(source: Path, output: Path, parent=None, *, input_artifact=None, phase_control=None,
                        simulator_finalizer=None) -> dict:
    environment = dict(os.environ if parent is None else parent)
    for name in list(environment):
        if (name.startswith("ACTIONS_") or name in {
                "GITHUB_TOKEN", "GH_TOKEN", "GITHUB_STEP_SUMMARY", "GITHUB_OUTPUT",
                "GITHUB_ENV", "GITHUB_PATH", "RUNNER_DEBUG", "PRIVATE_BROKER_URL",
                "PRIVATE_JOB_ID", "PRIVATE_SOURCE_SHA256", "PRIVATE_INPUT_ARTIFACT", "PRIVATE_PHASE_CONTROL",
                SIMULATOR_FINALIZER}):
            environment.pop(name, None)
    environment.update(RESULTS_DIR=str(output), GITHUB_WORKSPACE=str(source),
                       PRIVATE_SOURCE_DIR=str(source))
    if input_artifact is not None:
        environment["PRIVATE_INPUT_ARTIFACT"] = str(input_artifact)
    if phase_control is not None:
        environment["PRIVATE_PHASE_CONTROL"] = str(phase_control)
    if simulator_finalizer is not None:
        environment[SIMULATOR_FINALIZER] = str(simulator_finalizer)
    return environment


def artifact_descriptor(value) -> dict:
    if (not isinstance(value, dict) or set(value) != {"schema_version", "size", "sha256"}
            or type(value["schema_version"]) is not int or value["schema_version"] != 1
            or type(value["size"]) is not int or not 0 < value["size"] <= MAX_INPUT_ARTIFACT
            or not isinstance(value["sha256"], str) or not HEX.fullmatch(value["sha256"])):
        raise PrivateJobError("Invalid private artifact descriptor")
    return dict(value)


def read_artifact_descriptor(source: Path):
    path = source / ARTIFACT_DESCRIPTOR
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= 4096:
        raise PrivateJobError("Invalid private artifact descriptor file")

    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise PrivateJobError("Duplicate private artifact descriptor field")
            value[key] = item
        return value

    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=pairs)
    except (ValueError, UnicodeError) as error:
        raise PrivateJobError("Malformed private artifact descriptor") from error
    return artifact_descriptor(value)


def _unique_private_json(raw):
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise PrivateJobError("Duplicate private transport field")
            value[key] = item
        return value

    def constant(_value):
        raise PrivateJobError("Nonfinite private transport field")

    try:
        return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, UnicodeError) as error:
        raise PrivateJobError("Malformed private transport metadata") from error


def _sized_hash(value, maximum):
    return (isinstance(value, dict) and type(value.get("size")) is int
            and 0 < value["size"] <= maximum and isinstance(value.get("sha256"), str)
            and HEX.fullmatch(value["sha256"]) is not None)


def retained_artifact_transport(value):
    """Validate a frozen, explicit retained-result envelope without a URL."""
    if (not isinstance(value, dict) or set(value) != {
            "schema_version", "backend", "producer_job_id", "outer", "nested", "identity"}
            or type(value["schema_version"]) is not int or value["schema_version"] != 1
            or value["backend"] != "r2-retained-result" or not isinstance(value["producer_job_id"], str)):
        raise PrivateJobError("Invalid retained artifact transport")
    try:
        if str(uuid.UUID(value["producer_job_id"])) != value["producer_job_id"]:
            raise ValueError()
    except ValueError:
        raise PrivateJobError("Invalid retained artifact producer") from None
    outer, nested, identity = value["outer"], value["nested"], value["identity"]
    if (not _sized_hash(outer, MAX_RESULT) or set(outer) != {"size", "sha256", "parts"}
            or not _sized_hash(nested, MAX_INPUT_ARTIFACT) or set(nested) != {"member", "size", "sha256"}
            or nested["member"] != RETAINED_MEMBER or not _sized_hash(identity, MAX_ARTIFACT_IDENTITY)
            or set(identity) != {"size", "sha256"} or not isinstance(outer["parts"], list)
            or not 1 <= len(outer["parts"]) <= MAX_PARTS):
        raise PrivateJobError("Invalid retained artifact bounds or member")
    total = 0
    for index, part in enumerate(outer["parts"]):
        if (not _sized_hash(part, 4 * 1024 ** 2)
                or set(part) != {"index", "size", "sha256", "object_key"}
                or type(part["index"]) is not int or part["index"] != index
                or part["object_key"] != f'native-ci-results/v1/jobs/{value["producer_job_id"]}/result/{index}/{part["sha256"]}'):
            raise PrivateJobError("Invalid retained artifact part")
        total += part["size"]
    if total != outer["size"]:
        raise PrivateJobError("Retained artifact part lengths differ")
    return value


def _bounded_source_file(source, name, maximum):
    path = source / name
    if (path.is_symlink() or not path.is_file() or path.resolve().parent != source.resolve()
            or not stat.S_ISREG(path.stat().st_mode) or not 0 < path.stat().st_size <= maximum):
        raise PrivateJobError("Missing or unbounded pinned transport metadata")
    return path


def read_artifact_transport(source: Path):
    path = source / ARTIFACT_TRANSPORT
    if not path.exists() and not path.is_symlink():
        return None
    path = _bounded_source_file(source, ARTIFACT_TRANSPORT, MAX_TRANSPORT_DESCRIPTOR)
    value = retained_artifact_transport(_unique_private_json(path.read_bytes()))
    inner = read_artifact_descriptor(source)
    if inner != {"schema_version": 1, "size": value["nested"]["size"], "sha256": value["nested"]["sha256"]}:
        raise PrivateJobError("Pinned inner descriptor differs from retained transport")
    identity = _bounded_source_file(source, ARTIFACT_IDENTITY, MAX_ARTIFACT_IDENTITY)
    raw = identity.read_bytes()
    if len(raw) != value["identity"]["size"] or hashlib.sha256(raw).hexdigest() != value["identity"]["sha256"]:
        raise PrivateJobError("Pinned original identity differs from retained transport")
    _artifact_inventory(_unique_private_json(raw), value)
    return value


def _artifact_relative(name, *, regular=False):
    if (not isinstance(name, str) or not name or "\\" in name or ":" in name
            or any(ord(char) < 32 for char in name)):
        raise PrivateJobError("Unsafe private artifact member")
    path = PurePosixPath(name)
    if (path.is_absolute() or str(path) != name or any(part in {".", ".."} for part in path.parts)
            or any(part in {".git", ".build", "DerivedData", "SourcePackages"} for part in path.parts)
            or any(part.endswith(".app") or (part.endswith(".appex") and not (
                regular and index == 1 and path.parts[:2] == ("PlugIns", "AtlasWidgets.appex")))
                   for index, part in enumerate(path.parts))
            or path.suffix.lower() in {".p8", ".p12", ".pfx", ".pem", ".key", ".mobileprovision",
                                       ".swift", ".m", ".mm", ".c", ".cc", ".cpp", ".h", ".hpp", ".xcconfig"}
            or path.name in {"DevSecrets.swift", ".env"}):
        raise PrivateJobError("Unsupported private artifact member")
    return path


def _artifact_inventory(identity, transport):
    if (not isinstance(identity, dict) or type(identity.get("schema_version")) is not int
            or identity["schema_version"] != 1 or identity.get("private") is not True
            or identity.get("app_directory") != "app" or identity.get("archive_sha256") != transport["nested"]["sha256"]
            or type(identity.get("archive_bytes")) is not int or identity["archive_bytes"] != transport["nested"]["size"]
            or not isinstance(identity.get("files"), dict) or not 1 <= len(identity["files"]) <= MAX_ARTIFACT_FILES):
        raise PrivateJobError("Pinned private artifact identity differs")
    total, folded = 0, set()
    regular = identity.get("kind") == REGULAR_ARTIFACT_KIND
    for name, record in identity["files"].items():
        _artifact_relative(name, regular=regular)
        normal = unicodedata.normalize("NFC", name).casefold()
        if (normal in folded or not isinstance(record, dict) or set(record) != {"bytes", "sha256", "mode"}
                or type(record["bytes"]) is not int or record["bytes"] < 0
                or type(record["mode"]) is not int or record["mode"] not in {0o644, 0o755}
                or not isinstance(record["sha256"], str) or not HEX.fullmatch(record["sha256"])):
            raise PrivateJobError("Invalid private artifact inventory")
        folded.add(normal)
        total += record["bytes"]
    if total > (MAX_EXPANDED_REGULAR_ARTIFACT if regular else MAX_EXPANDED_ARTIFACT):
        raise PrivateJobError("Private artifact inventory expansion limit")
    if any('/'.join(name.split('/')[:index]) in folded
           for name in folded for index in range(1, len(name.split('/')))):
        raise PrivateJobError("Private artifact file/directory collision")
    return identity["files"]


def extract_retained_artifact(outer_path, output, transport, identity_path):
    """Extract one pinned opaque ZIP, verify every app member, never expand app."""
    transport = retained_artifact_transport(transport)
    if output.exists() or output.is_symlink() or output.parent.is_symlink():
        raise PrivateJobError("Private artifact output already exists")
    for path, maximum in ((outer_path, MAX_RESULT), (identity_path, MAX_ARTIFACT_IDENTITY)):
        if (path.is_symlink() or not path.is_file() or not stat.S_ISREG(path.stat().st_mode)
                or not 0 < path.stat().st_size <= maximum):
            raise PrivateJobError("Retained artifact input is not a bounded regular file")
    outer_digest = hashlib.sha256()
    with outer_path.open("rb") as stream:
        for data in iter(lambda: stream.read(1024 * 1024), b""):
            outer_digest.update(data)
    if outer_path.stat().st_size != transport["outer"]["size"] or outer_digest.hexdigest() != transport["outer"]["sha256"]:
        raise PrivateJobError("Retained outer archive integrity differs")
    raw_identity = identity_path.read_bytes()
    if len(raw_identity) != transport["identity"]["size"] or hashlib.sha256(raw_identity).hexdigest() != transport["identity"]["sha256"]:
        raise PrivateJobError("Pinned original identity integrity differs")
    identity = _unique_private_json(raw_identity)
    inventory = _artifact_inventory(identity, transport)
    created = False
    try:
        with zipfile.ZipFile(outer_path) as outer:
            entries, seen = outer.infolist(), {}
            if not 1 <= len(entries) <= MAX_FILES or sum(item.file_size for item in entries) > MAX_RESULT_INPUT:
                raise PrivateJobError("Retained outer archive expansion limit")
            for entry in entries:
                if ":" in entry.filename or any(ord(char) < 32 for char in entry.filename):
                    raise PrivateJobError("Unsafe retained outer archive path")
                name = source_name(entry.filename)
                normal = unicodedata.normalize("NFC", name).casefold()
                kind = stat.S_IFMT(entry.external_attr >> 16)
                if (normal in seen or entry.is_dir() or entry.flag_bits & 1
                        or kind not in {0, stat.S_IFREG} or entry.file_size < 0):
                    raise PrivateJobError("Unsafe retained outer archive member")
                seen[normal] = entry
            if any('/'.join(name.split('/')[:index]) in seen
                   for name in seen for index in range(1, len(name.split('/')))):
                raise PrivateJobError("Retained outer file/directory collision")
            member = outer.getinfo(RETAINED_MEMBER)
            if member.file_size != transport["nested"]["size"] or outer.testzip() is not None:
                raise PrivateJobError("Retained outer CRC or nested length differs")
            fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
            digest, size = hashlib.sha256(), 0
            with os.fdopen(fd, "wb") as target, outer.open(member) as source:
                for data in iter(lambda: source.read(1024 * 1024), b""):
                    size += len(data)
                    if size > transport["nested"]["size"]:
                        raise PrivateJobError("Nested private artifact size limit")
                    target.write(data)
                    digest.update(data)
            if size != transport["nested"]["size"] or digest.hexdigest() != transport["nested"]["sha256"]:
                raise PrivateJobError("Nested private artifact integrity differs")
        with zipfile.ZipFile(output) as inner:
            entries = inner.infolist()
            if (len(entries) != len(inventory) or len({item.filename for item in entries}) != len(entries)
                    or {item.filename for item in entries} != {"app/" + name for name in inventory}):
                raise PrivateJobError("Private artifact member inventory differs")
            for entry in entries:
                relative = entry.filename[4:]
                _artifact_relative(relative, regular=identity.get("kind") == REGULAR_ARTIFACT_KIND)
                record, mode = inventory[relative], entry.external_attr >> 16
                if (entry.is_dir() or entry.flag_bits & 1 or stat.S_IFMT(mode) not in {0, stat.S_IFREG}
                        or (mode & 0o777) != record["mode"] or entry.file_size != record["bytes"]):
                    raise PrivateJobError("Private artifact member type or mode differs")
                digest, size = hashlib.sha256(), 0
                with inner.open(entry) as source:
                    for data in iter(lambda: source.read(1024 * 1024), b""):
                        size += len(data)
                        if size > record["bytes"]:
                            raise PrivateJobError("Private artifact member exceeds pinned bytes")
                        digest.update(data)
                if size != record["bytes"] or digest.hexdigest() != record["sha256"]:
                    raise PrivateJobError("Private artifact member integrity differs")
    except BaseException as error:
        if created:
            output.unlink(missing_ok=True)
        if isinstance(error, (PrivateJobError, KeyboardInterrupt, SystemExit)):
            raise
        raise PrivateJobError("Retained private artifact archive is invalid") from error


def source_name(name: str) -> str:
    if not isinstance(name, str) or not name or "\\" in name or "\x00" in name:
        raise PrivateJobError("Invalid source path")
    raw_parts = name.rstrip("/").split("/")
    path = PurePosixPath(name)
    if (path.is_absolute() or any(part in {"", ".", ".."} for part in raw_parts)
            or ":" in raw_parts[0]):
        raise PrivateJobError("Unsafe source path")
    return "/".join(raw_parts)


def extract_source(archive: Path, destination: Path) -> None:
    """Check the complete central directory before writing source files."""
    with zipfile.ZipFile(archive) as source:
        entries = source.infolist()
        if not entries or len(entries) > MAX_FILES:
            raise PrivateJobError("Invalid source file count")
        checked = []
        names = {}
        total = 0
        for entry in entries:
            relative = source_name(entry.filename)
            folded = unicodedata.normalize("NFC", relative).casefold()
            if folded in names:
                raise PrivateJobError("Duplicate source path")
            mode = entry.external_attr >> 16
            kind = stat.S_IFMT(mode)
            directory = entry.is_dir()
            if (entry.flag_bits & 1 or kind not in {0, stat.S_IFREG, stat.S_IFDIR}
                    or (directory and kind == stat.S_IFREG)
                    or (not directory and kind == stat.S_IFDIR)):
                raise PrivateJobError("Unsupported source entry")
            total += entry.file_size
            if entry.file_size < 0 or total > MAX_EXPANDED_SOURCE:
                raise PrivateJobError("Source expansion limit")
            names[folded] = directory
            checked.append((entry, relative, mode, directory))
        for folded in names:
            parts = folded.split("/")
            if any(names.get("/".join(parts[:index])) is False
                   for index in range(1, len(parts))):
                raise PrivateJobError("Source file/directory collision")
        entrypoint = next((item for item in checked if item[1] == ENTRYPOINT), None)
        if entrypoint is None or entrypoint[3]:
            raise PrivateJobError("Missing private entrypoint")
        destination.mkdir(mode=0o700, parents=True, exist_ok=False)
        for entry, relative, mode, directory in checked:
            target = destination.joinpath(*PurePosixPath(relative).parts)
            if directory:
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
                continue
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with source.open(entry) as input_file, target.open("xb") as output_file:
                shutil.copyfileobj(input_file, output_file, 1024 * 1024)
            if target.stat().st_size != entry.file_size:
                raise PrivateJobError("Source length mismatch")
            target.chmod(0o700 if mode & 0o111 else 0o600)


class Broker:
    def __init__(self, origin: str, job: str, environment=None, opener=None):
        parsed = urllib.parse.urlsplit(origin)
        if (parsed.scheme != "https" or not parsed.netloc or parsed.username
                or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in {"", "/"}):
            raise PrivateJobError("Invalid broker origin")
        try:
            if str(uuid.UUID(job)) != job:
                raise ValueError()
        except ValueError:
            raise PrivateJobError("Invalid job identifier") from None
        self.base = origin.rstrip("/") + "/jobs/" + job
        self.environment = os.environ if environment is None else environment
        self.opener = opener or urllib.request.build_opener(NoRedirect())
        self.max_result_parts = None
        self._result_limit_seen = False
        self._result_limit_invalid = False

    def observe_result_limit(self, headers):
        values = [value for name, value in headers.items()
                  if name.lower() == "x-private-ci-max-result-parts"]
        try:
            if not values:
                limit = None
            elif (len(values) != 1 or not isinstance(values[0], str)
                  or re.fullmatch(r"[1-9][0-9]?", values[0]) is None
                  or int(values[0]) > MAX_PARTS):
                raise PrivateJobError("Invalid source result limit")
            else:
                limit = int(values[0])
            if self._result_limit_seen and limit != self.max_result_parts:
                raise PrivateJobError("Source result limit changed")
        except PrivateJobError:
            # Even the failure diagnostic must not upload under an ambiguous cap.
            self._result_limit_invalid = True
            raise
        self.max_result_parts = limit
        self._result_limit_seen = True

    def token(self, *, deadline=None) -> str:
        endpoint = self.environment.get("ACTIONS_ID_TOKEN_REQUEST_URL", "")
        credential = self.environment.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")
        parsed = urllib.parse.urlsplit(endpoint)
        if (parsed.scheme != "https" or not parsed.netloc or parsed.username
                or parsed.password or parsed.fragment or not credential):
            raise PrivateJobError("OIDC context unavailable")
        query = [(key, value) for key, value in urllib.parse.parse_qsl(parsed.query)
                 if key != "audience"]
        query.append(("audience", AUDIENCE))
        url = urllib.parse.urlunsplit(parsed._replace(query=urllib.parse.urlencode(query)))
        request = urllib.request.Request(url, headers={"Authorization": "Bearer " + credential,
                                                       "User-Agent": USER_AGENT})
        with self.opener.open(request, timeout=remaining_timeout(deadline, 30)) as response:
            payload = response.read(64 * 1024 + 1)
        if len(payload) > 64 * 1024:
            raise PrivateJobError("Invalid OIDC response")
        value = json.loads(payload).get("value")
        if not isinstance(value, str) or not 100 <= len(value) <= 32 * 1024:
            raise PrivateJobError("Invalid OIDC token")
        return value

    def request(self, suffix: str, *, method="GET", data=None, headers=None, deadline=None):
        fields = dict(headers or {})
        if any(not isinstance(name, str) or name.lower() in {
                "authorization", "user-agent", "content-length", "host"} for name in fields):
            raise PrivateJobError("Reserved transfer header")
        fields.update(Authorization="Bearer " + self.token(deadline=deadline), **{"User-Agent": USER_AGENT})
        if data is not None:
            fields["Content-Length"] = str(len(data))
        request = urllib.request.Request(self.base + suffix, data=data, headers=fields, method=method)
        return self.opener.open(request, timeout=remaining_timeout(deadline, 60))

    def download(self, output: Path, expected_sha256: str, *, wait_seconds=180):
        if not HEX.fullmatch(expected_sha256):
            raise PrivateJobError("Invalid source fingerprint")
        if output.exists() or output.is_symlink():
            raise PrivateJobError("Private source output already exists")
        deadline = time.monotonic() + wait_seconds
        diagnostic = {"stage": "source-request", "failure_category": "deadline"}
        while True:
            if time.monotonic() >= deadline:
                failure = PrivateJobError("Private source unavailable")
                failure.retained_diagnostic = diagnostic
                raise failure from None
            created, response_status, written = False, None, 0
            stage, correlation = "source-request", {}
            try:
                with self.request("/source", deadline=deadline) as response:
                    stage, response_status = "source-response-identity", response.status
                    correlation = retained_correlation(response.headers)
                    if response_status == 200:
                        self.observe_result_limit(response.headers)
                    announced = response.headers.get("Content-Length", "")
                    if response_status != 200 or not re.fullmatch(r"[1-9][0-9]{0,7}", announced) or int(announced) > MAX_SOURCE:
                        raise PrivateJobError("Invalid source size")
                    if response.headers.get("X-Content-Sha256") != expected_sha256:
                        raise PrivateJobError("Source identity mismatch")
                    stage = "source-output-open"
                    descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    created = True
                    size, digest = 0, hashlib.sha256()
                    with os.fdopen(descriptor, "wb") as target:
                        stage = "source-archive-length"
                        while True:
                            remaining_timeout(deadline, 60)
                            block = response.read(min(1024 * 1024, int(announced) - size + 1))
                            remaining_timeout(deadline, 60)
                            if not block:
                                break
                            size += len(block)
                            if size > int(announced):
                                raise PrivateJobError("Source size limit")
                            target.write(block)
                            written = size
                            digest.update(block)
                        stage = "source-archive-integrity"
                        if size != int(announced) or digest.hexdigest() != expected_sha256:
                            raise PrivateJobError("Source integrity failure")
                remaining_timeout(deadline, 60)
                return
            except BaseException as error:
                if created:
                    output.unlink(missing_ok=True)
                retry = isinstance(error, (urllib.error.URLError, http.client.IncompleteRead,
                    http.client.RemoteDisconnected, ConnectionResetError, TimeoutError))
                category = "transport" if retry else {"source-request": "invalid-response", "source-response-identity": "invalid-response",
                    "source-output-open": "output", "source-archive-length": "integrity",
                    "source-archive-integrity": "integrity"}.get(stage, "deadline")
                if isinstance(error, PrivateJobError) and str(error) == "Private transfer deadline":
                    category = "deadline"
                if isinstance(error, TimeoutError):
                    category = "timeout"
                if isinstance(error, urllib.error.HTTPError):
                    category = "http"
                    retry = error.code in {404, 409, 429, 500, 502, 503, 504}
                diagnostic = retained_failure_diagnostic(stage, error, response_status)
                diagnostic.update(correlation, failure_category=category, written_bytes=written)
                if diagnostic.get("worker_error") in {"invalid_token", "unauthorized", "unknown_signing_key", "run_not_allowed"}:
                    retry = False
                if not retry or time.monotonic() >= deadline:
                    failure = PrivateJobError("Private source unavailable")
                    failure.retained_diagnostic = diagnostic
                    raise failure from None
            time.sleep(min(3, max(0, deadline - time.monotonic())))

    def download_artifact(self, output: Path, descriptor: dict, *, wait_seconds=90):
        """Transfer opaque private bytes; only the private native job may unpack them."""
        expected = artifact_descriptor(descriptor)
        if output.exists() or output.is_symlink():
            raise PrivateJobError("Private artifact output already exists")
        deadline = time.monotonic() + wait_seconds
        while True:
            created = False
            stage, response_status, written = "artifact-request", None, 0
            matches = {}
            try:
                with self.request("/artifact", deadline=deadline if wait_seconds else None) as response:
                    stage, response_status = "artifact-response-identity", response.status
                    announced = response.headers.get("Content-Length", "")
                    matches["content_length_matches"] = bool(re.fullmatch(r"[1-9][0-9]{0,8}", announced)
                        and int(announced) == expected["size"])
                    matches["sha256_header_matches"] = response.headers.get("X-Content-Sha256") == expected["sha256"]
                    if response.status != 200 or not matches["content_length_matches"]:
                        raise PrivateJobError("Private artifact size mismatch")
                    if not matches["sha256_header_matches"]:
                        raise PrivateJobError("Private artifact identity mismatch")
                    stage = "artifact-output-open"
                    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    created = True
                    size, digest = 0, hashlib.sha256()
                    with os.fdopen(fd, "wb") as target:
                        stage = "artifact-archive-length"
                        while block := response.read(min(1024 * 1024, expected["size"] - size + 1)):
                            size += len(block)
                            if size > expected["size"]:
                                raise PrivateJobError("Private artifact size limit")
                            target.write(block)
                            written = size
                            digest.update(block)
                        if size != expected["size"]:
                            raise PrivateJobError("Private artifact integrity failure")
                        stage = "artifact-archive-integrity"
                        matches["digest_matches"] = digest.hexdigest() == expected["sha256"]
                        if not matches["digest_matches"]:
                            raise PrivateJobError("Private artifact integrity failure")
                return
            except BaseException as error:
                if created:
                    output.unlink(missing_ok=True)
                retry = isinstance(error, urllib.error.URLError)
                if isinstance(error, urllib.error.HTTPError):
                    retry = error.code in {404, 409, 429, 500, 502, 503, 504}
                if not retry or time.monotonic() >= deadline:
                    failure = PrivateJobError("Private artifact unavailable or invalid")
                    failure.retained_diagnostic = retained_failure_diagnostic(stage, error, response_status)
                    failure.retained_diagnostic.update(expected_bytes=expected["size"], written_bytes=written, **matches)
                    raise failure from None
            time.sleep(min(3, max(0, deadline - time.monotonic())))

    def download_retained_artifact(self, output: Path, descriptor: dict, *, wait_seconds=90):
        """Fetch bounded retained parts with this consumer's fresh OIDC identity."""
        expected = retained_artifact_transport(descriptor)["outer"]
        if output.exists() or output.is_symlink():
            raise PrivateJobError("Private retained input already exists")
        deadline = time.monotonic() + wait_seconds
        created, stage, response_status = False, "artifact-output-open", None
        try:
            fd = os.open(output, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
            whole = hashlib.sha256()
            with os.fdopen(fd, "w+b") as target:
                for part in expected["parts"]:
                    verified_offset = target.tell()
                    while True:
                        try:
                            stage, response_status = "artifact-request", None
                            with self.request("/artifact/" + str(part["index"]),
                                              deadline=deadline if wait_seconds else None) as response:
                                stage = "artifact-response-identity"
                                response_status = response.status
                                announced = response.headers.get("Content-Length", "")
                                if (response.status != 200 or not re.fullmatch(r"[1-9][0-9]{0,8}", announced)
                                        or int(announced) != part["size"]
                                        or response.headers.get("X-Content-Sha256") != part["sha256"]):
                                    raise PrivateJobError("Retained artifact response identity differs")
                                remaining, digest, candidate = part["size"], hashlib.sha256(), whole.copy()
                                stage = "artifact-part-length"
                                while remaining:
                                    if wait_seconds > 0 and time.monotonic() >= deadline:
                                        raise PrivateJobError("Private retained transfer deadline")
                                    data = response.read(min(65536, remaining))
                                    if not data or len(data) > remaining:
                                        raise PrivateJobError("Retained artifact part length differs")
                                    remaining -= len(data)
                                    target.write(data)
                                    digest.update(data)
                                    candidate.update(data)
                                if wait_seconds > 0 and time.monotonic() >= deadline:
                                    raise PrivateJobError("Private retained transfer deadline")
                                if response.read(1):
                                    raise PrivateJobError("Retained artifact part length differs")
                                stage = "artifact-part-integrity"
                                if digest.hexdigest() != part["sha256"]:
                                    raise PrivateJobError("Retained artifact part integrity differs")
                            stage = "artifact-part-length"
                            if wait_seconds > 0 and time.monotonic() >= deadline:
                                raise PrivateJobError("Private retained transfer deadline")
                            whole = candidate
                            break
                        except BaseException as error:
                            # The prefix is already verified. Discard only bytes from
                            # this failed attempt; its candidate hash is never adopted.
                            target.seek(verified_offset)
                            target.truncate()
                            retry = isinstance(error, (urllib.error.URLError, http.client.IncompleteRead,
                                http.client.RemoteDisconnected, ConnectionResetError, TimeoutError))
                            if isinstance(error, urllib.error.HTTPError):
                                retry = error.code in {404, 409, 429, 500, 502, 503, 504}
                            if not retry or time.monotonic() >= deadline:
                                raise
                            time.sleep(min(3, max(0, deadline - time.monotonic())))
                stage = "artifact-archive-integrity"
                if wait_seconds > 0 and time.monotonic() >= deadline:
                    raise PrivateJobError("Private retained transfer deadline")
                if target.tell() != expected["size"] or whole.hexdigest() != expected["sha256"]:
                    raise PrivateJobError("Retained artifact archive integrity differs")
                if wait_seconds > 0 and time.monotonic() >= deadline:
                    raise PrivateJobError("Private retained transfer deadline")
        except BaseException as error:
            if created:
                output.unlink(missing_ok=True)
            failure = PrivateJobError("Private retained artifact unavailable or invalid")
            failure.retained_diagnostic = retained_failure_diagnostic(stage, error, response_status)
            raise failure from None

    def upload(self, archive: Path, exit_code: int, status: str, *, require_retained_r2=False):
        if self._result_limit_invalid:
            raise PrivateJobError("Invalid source result limit")
        if not 0 < archive.stat().st_size <= MAX_RESULT:
            raise PrivateJobError("Result archive size limit")
        part_limit = MAX_PARTS if self.max_result_parts is None else min(MAX_PARTS, self.max_result_parts)
        if self.max_result_parts is not None and archive.stat().st_size > part_limit * CHUNK_SIZE:
            raise PrivateJobError("Result archive size limit")
        archive_hash = hashlib.sha256()
        parts = []
        with archive.open("rb") as stream:
            while chunk := stream.read(CHUNK_SIZE):
                index = len(parts)
                if index >= part_limit:
                    raise PrivateJobError("Result chunk limit")
                digest = hashlib.sha256(chunk).hexdigest()
                self._post("/result/" + str(index), chunk,
                           {"Content-Type": "application/octet-stream", "X-Chunk-Sha256": digest},
                           success_statuses=(200, 201))
                archive_hash.update(chunk)
                parts.append({"index": index, "size": len(chunk), "sha256": digest})
        manifest = {"status": status, "exit_code": exit_code, "parts": parts,
                    "total_bytes": archive.stat().st_size, "archive_sha256": archive_hash.hexdigest()}
        raw = self._post("/complete", json.dumps(manifest, separators=(",", ":")).encode(),
                         {"Content-Type": "application/json"})
        if require_retained_r2:
            receipt = _unique_private_json(raw)
            if (not isinstance(receipt, dict) or receipt.get("complete") is not True
                    or receipt.get("result_storage") != "r2" or receipt.get("retained") is not True
                    or receipt.get("archive_sha256") != manifest["archive_sha256"]):
                raise PrivateJobError("Durable R2 completion receipt unavailable")
            return {"result_storage": "r2", "retained": True, "archive_sha256": manifest["archive_sha256"]}

    def _post(self, suffix, payload, headers, *, success_statuses=(200,)):
        # Result parts may reach another edge after its negative KV cache has
        # been filled. Keep the identical write idempotent while allowing that
        # documented propagation window; never retry authentication failures.
        deadline = time.monotonic() + POST_RETRY_SECONDS
        delay = 1
        while True:
            try:
                with self.request(suffix, method="POST", data=payload, headers=headers,
                                  deadline=deadline) as response:
                    if response.status not in success_statuses:
                        raise PrivateJobError("Private result transfer failed")
                    raw = response.read(64 * 1024 + 1)
                    if len(raw) > 64 * 1024:
                        raise PrivateJobError("Private result response limit")
                return raw
            except urllib.error.HTTPError as error:
                if error.code not in {409, 429, 500, 502, 503, 504}:
                    raise PrivateJobError("Private result transfer failed") from None
            except urllib.error.URLError:
                pass
            remaining = remaining_timeout(deadline, delay)
            time.sleep(remaining)
            delay = min(5, delay * 2)


def read_private_phase(output: Path):
    """Read one bounded local enum; private strings never enter public output."""
    directory_fd, descriptor = None, None
    try:
        directory_fd = os.open(output, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        parent = os.fstat(directory_fd)
        if parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) & 0o077:
            return None
        descriptor = os.open(PHASE_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        before = os.fstat(descriptor)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid() or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) != 0o600 or not 0 < before.st_size <= 256):
            return None
        raw = os.read(descriptor, 257)
        after, named = os.fstat(descriptor), os.stat(PHASE_FILE, dir_fd=directory_fd, follow_symlinks=False)
        fields = ("st_dev", "st_ino", "st_uid", "st_gid", "st_mode", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns")
        if len(raw) != before.st_size or any(getattr(before, key) != getattr(after, key)
                or getattr(after, key) != getattr(named, key) for key in fields):
            return None
        value = _unique_private_json(raw)
        if (not isinstance(value, dict) or set(value) != {"schema_version", "phase", "event"}
                or type(value["schema_version"]) is not int or value["schema_version"] != 1
                or value["phase"] not in PRIVATE_PHASES or value["event"] not in PHASE_EVENTS):
            return None
        return value["phase"], value["event"]
    except (OSError, ValueError, TypeError, PrivateJobError):
        return None
    finally:
        for owned in (descriptor, directory_fd):
            if owned is not None:
                try: os.close(owned)
                except OSError: pass


def write_private_phase(phase, event):
    """Best-effort enum mirror in launcher-owned control beside private results."""
    directory_fd, temporary, identity = None, None, None
    try:
        if phase not in PRIVATE_PHASES or event not in PHASE_EVENTS:
            return False
        output = Path(os.environ.get("PRIVATE_PHASE_CONTROL", ""))
        results = Path(os.environ.get("RESULTS_DIR", ""))
        if (not output.is_absolute() or not results.is_absolute() or output.name != "phase-control"
                or output.parent != results.parent or output == results
                or ".." in output.parts or ".." in results.parts):
            return False
        context = results.lstat()
        if (not stat.S_ISDIR(context.st_mode) or context.st_uid != os.getuid()
                or stat.S_IMODE(context.st_mode) & 0o077):
            return False
        directory_fd = os.open(output, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        parent = os.fstat(directory_fd)
        if parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) & 0o077:
            return False
        try:
            existing = os.stat(PHASE_FILE, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and (not stat.S_ISREG(existing.st_mode) or existing.st_uid != os.getuid()
                or existing.st_nlink != 1 or stat.S_IMODE(existing.st_mode) != 0o600):
            return False
        raw = json.dumps({"schema_version": 1, "phase": phase, "event": event},
                         sort_keys=True, separators=(",", ":")).encode()
        if len(raw) > 256:
            return False
        temporary = ".private-ci-phase-" + uuid.uuid4().hex
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=directory_fd)
        with os.fdopen(descriptor, "wb") as stream:
            info = os.fstat(stream.fileno()); identity = info.st_dev, info.st_ino
            os.fchmod(stream.fileno(), 0o600)
            if stream.write(raw) != len(raw):
                return False
        os.replace(temporary, PHASE_FILE, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        return True
    except (OSError, ValueError, TypeError):
        return False
    finally:
        if directory_fd is not None:
            if temporary is not None and identity is not None:
                try:
                    info = os.stat(temporary, dir_fd=directory_fd, follow_symlinks=False)
                    if (info.st_dev, info.st_ino) == identity:
                        os.unlink(temporary, dir_fd=directory_fd)
                except OSError: pass
            try: os.close(directory_fd)
            except OSError: pass


def public_phase(phase, event, started):
    if (not isinstance(phase, str) or not isinstance(event, str)
            or phase not in PRIVATE_PHASES | LAUNCHER_PHASES or event not in PHASE_EVENTS
            or event == "failed" and phase != "simulator-cleanup"):
        return
    try:
        elapsed = max(0, min(86400, int(time.monotonic() - started)))
        row = json.dumps({"phase": phase, "event": event, "elapsed_seconds": elapsed}, sort_keys=True)
        sys.stdout.write(row + "\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass  # Console observation must not alter a private result.


def observe_private_phase(control, started, child_started, stopped):
    """Optional daemon observations; this worker never decides a child outcome."""
    try:
        child_started.wait()
        if stopped.is_set():
            return
        observed, heartbeat = ("private-execution", "started"), time.monotonic() + 60
        if stopped.is_set():
            return
        public_phase(*observed, started)
        while not stopped.is_set():
            current = read_private_phase(control) if control is not None else None
            if stopped.is_set():
                return
            if current is None:
                current = observed if observed == ("private-execution", "started") else ("phase-unavailable", "started")
            now = time.monotonic()
            if current != observed or now >= heartbeat:
                if stopped.is_set():
                    return
                public_phase(*current, started)
                observed, heartbeat = current, now + 60
            stopped.wait(15)
    except BaseException:
        pass  # threading must never render private exception text or affect CI.


def read_private_live_status(output):
    """Read only the owned, atomic diagnostic snapshot, never arbitrary paths."""
    directory_fd, descriptor = None, None
    try:
        directory_fd = os.open(output, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        parent = os.fstat(directory_fd)
        if parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) & 0o077:
            return None
        name = "private-live-status.json"
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        before = os.fstat(descriptor)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid() or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) != 0o600 or not 0 < before.st_size <= 12 * 1024):
            return None
        raw = os.read(descriptor, 12 * 1024 + 1)
        after, named = os.fstat(descriptor), os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        fields = ("st_dev", "st_ino", "st_uid", "st_gid", "st_mode", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns")
        if len(raw) != before.st_size or any(getattr(before, key) != getattr(after, key)
                or getattr(after, key) != getattr(named, key) for key in fields):
            return None
        value = _unique_private_json(raw)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, TypeError, PrivateJobError):
        return None
    finally:
        for owned in (descriptor, directory_fd):
            if owned is not None:
                try: os.close(owned)
                except OSError: pass


def relay_private_status(output, broker, source_sha256, child_started, stopped):
    """Best-effort private diagnostics; never control or report a child outcome."""
    try:
        job_id = urllib.parse.urlsplit(broker.base).path.rsplit("/", 1)[-1]
        run_id = broker.environment.get("GITHUB_RUN_ID", "")
        run_attempt = broker.environment.get("GITHUB_RUN_ATTEMPT", "")
        if (str(uuid.UUID(job_id)) != job_id or not isinstance(source_sha256, str)
                or HEX.fullmatch(source_sha256) is None
                or re.fullmatch(r"[1-9][0-9]{0,19}", run_id) is None
                or re.fullmatch(r"[1-9][0-9]{0,8}", run_attempt) is None):
            return
        child_started.wait()
        sequence = 0
        while not stopped.is_set():
            try:
                observation = read_private_live_status(output)
                if observation is not None and not stopped.is_set():
                    observed_at = observation.get("observed_at")
                    if type(observed_at) is not int or not 0 < observed_at <= int(time.time()) + 30:
                        raise ValueError("Invalid private observation timestamp")
                    sequence += 1
                    payload = json.dumps({"schema_version": 1, "job_id": job_id,
                        "source_sha256": source_sha256, "run_id": run_id, "run_attempt": run_attempt,
                        "sequence": sequence, "observed_at": observed_at, "observation": observation},
                        separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
                    if len(payload) <= 16 * 1024 and not stopped.is_set():
                        with broker.request("/status", method="POST", data=payload,
                                headers={"Content-Type": "application/json"}, deadline=time.monotonic() + 5):
                            pass  # No response body or retry is needed for observation.
            except BaseException:
                pass  # No retries, console output, or influence on the archive.
            stopped.wait(60)
    except BaseException:
        pass


def execute_private(source: Path, output: Path, timeout_seconds: int, *, parent_environment=None,
                    input_artifact=None, progress_started=None, broker=None, source_sha256=None,
                    simulator_finalizer=None) -> int:
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    control = output.parent / "phase-control"
    try:
        control.mkdir(mode=0o700)
    except OSError:
        control = None  # Never reuse an existing observation channel.
    with (output / "entrypoint.log").open("wb") as log:
        stopped, child_started = None, None
        try:
            stopped, child_started = threading.Event(), threading.Event()
            started = time.monotonic() if progress_started is None else progress_started
            observer = threading.Thread(target=observe_private_phase,
                args=(control, started, child_started, stopped), daemon=True)
            observer.start()  # Observer startup spends no running-child deadline.
            if broker is not None:
                try:
                    threading.Thread(target=relay_private_status,
                        args=(output, broker, source_sha256, child_started, stopped), daemon=True).start()
                except BaseException:
                    pass
        except BaseException as error:
            if stopped is not None: stopped.set()
            if child_started is not None: child_started.set()
            if isinstance(error, PrivateJobError) or not isinstance(error, Exception):
                raise
            stopped, child_started = None, None
        process = None
        try:
            process = subprocess.Popen([sys.executable, str(source / ENTRYPOINT)], cwd=source,
                env=private_environment(source, output, parent_environment, input_artifact=input_artifact,
                                        phase_control=control, simulator_finalizer=simulator_finalizer), stdout=log,
                stderr=subprocess.STDOUT, start_new_session=True)
            if child_started is not None: child_started.set()
            code = process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            if process is not None: terminate_private(process)
            code = 124
        except BaseException:
            if process is not None: terminate_private(process)
            raise
        finally:
            if stopped is not None: stopped.set()
            if child_started is not None: child_started.set()
    return max(0, min(255, code if code >= 0 else 128 - code))


def terminate_private(process) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def result_archive(output: Path, destination: Path) -> None:
    """Only explicit private result files; never follow links to runner data."""
    files, total = [], 0
    for path in sorted(output.rglob("*")):
        if path.is_symlink():
            raise PrivateJobError("Unsupported result link")
        if path.is_dir():
            continue
        if not path.is_file() or not stat.S_ISREG(path.stat().st_mode):
            raise PrivateJobError("Unsupported result file")
        total += path.stat().st_size
        if total > MAX_RESULT_INPUT or len(files) >= MAX_FILES:
            raise PrivateJobError("Private result limit")
        files.append(path)
    with zipfile.ZipFile(destination, "x", compression=zipfile.ZIP_DEFLATED,
                         compresslevel=4, allowZip64=True) as archive:
        for path in files:
            archive.write(path, path.relative_to(output).as_posix())
            if destination.stat().st_size > MAX_RESULT:
                raise PrivateJobError("Private result archive limit")
    destination.chmod(0o600)
    if not 0 < destination.stat().st_size <= MAX_RESULT:
        raise PrivateJobError("Private result archive limit")


def validate_execution_budget(source: Path, timeout_seconds: int, device_archive_budget: bool,
                              simulator_smoke: bool = False) -> None:
    if not device_archive_budget and not simulator_smoke:
        if not 1 <= timeout_seconds <= 3000:
            raise PrivateJobError("Invalid job timeout")
        return
    if device_archive_budget and (simulator_smoke or timeout_seconds != 4200):
        raise PrivateJobError("Invalid device archive timeout")
    path = source / "bundle-provenance.json"
    if path.is_symlink() or not path.is_file() or not 1 <= path.stat().st_size <= 4 * 1024 ** 2:
        raise PrivateJobError("Private execution mode authorization unavailable")
    value = _unique_private_json(path.read_bytes())
    if simulator_smoke:
        if (timeout_seconds != 3000 or not isinstance(value, dict) or value.get("ci_suite") not in {"simulator-smoke", "native-mobile-agent-smoke"}
                or "production_validation" in value or "production_archive_only" in value):
            raise PrivateJobError("Expected a simulator smoke bundle")
        return
    descriptor = value.get("production_validation") if isinstance(value, dict) else None
    if (not isinstance(value, dict) or value.get("ci_suite") != "native-production-validation"
            or descriptor != {"schema_version": 1, "mode": "ios-device-release"}
            or type(descriptor.get("schema_version")) is not int
            or value.get("production_archive_only") is not True):
        raise PrivateJobError("Extended budget requires the explicit production device archive")


def _owned_bytes(path, maximum, *, private=False, hash_only=False):
    """Stable bounded reads; a child cannot hand off a link to another file."""
    for parent in path.parents:
        if parent.is_symlink():
            raise PrivateJobError("Linked simulator handoff directory")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(descriptor)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid() or before.st_nlink != 1
                or not 0 < before.st_size <= maximum
                or private and stat.S_IMODE(before.st_mode) != 0o600):
            raise PrivateJobError("Invalid simulator handoff file")
        blocks, size, digest = [], 0, hashlib.sha256()
        while block := os.read(descriptor, min(65536, maximum + 1 - size)):
            size += len(block)
            digest.update(block)
            if not hash_only:
                blocks.append(block)
            if size > maximum:
                raise PrivateJobError("Simulator handoff file limit")
        after, named = os.fstat(descriptor), path.lstat()
        fields = ("st_dev", "st_ino", "st_mode", "st_nlink", "st_uid", "st_size", "st_mtime_ns", "st_ctime_ns")
        if size != before.st_size or any(getattr(before, key) != getattr(after, key)
                or getattr(after, key) != getattr(named, key) for key in fields):
            raise PrivateJobError("Simulator handoff changed during read")
        return (digest.hexdigest(), size) if hash_only else b"".join(blocks)
    finally:
        os.close(descriptor)


def _simulator_environment(developer):
    environment = {key: value for key, value in os.environ.items()
                   if key in {"HOME", "USER", "LOGNAME", "TMPDIR", "LANG"} or key.startswith("LC_")}
    environment.update(PATH="/usr/bin:/bin:/usr/sbin:/sbin", DEVELOPER_DIR=developer)
    return environment


def _simulator_command(command, developer, timeout=15):
    result = subprocess.run(command, env=_simulator_environment(developer),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)
    if result.returncode or len(result.stdout) > 1024 * 1024:
        raise PrivateJobError("Owned simulator command failed")
    return result.stdout


def _simulator_inventory(tool, developer):
    value = _unique_private_json(_simulator_command([tool, "list", "devices", "--json"], developer))
    devices = value.get("devices") if isinstance(value, dict) else None
    if not isinstance(devices, dict):
        raise PrivateJobError("Invalid simulator inventory")
    rows = {}
    for runtime, entries in devices.items():
        if not isinstance(runtime, str) or not isinstance(entries, list):
            raise PrivateJobError("Invalid simulator inventory runtime")
        for entry in entries:
            identifier = entry.get("udid") if isinstance(entry, dict) else None
            if (not isinstance(identifier, str) or str(uuid.UUID(identifier)).upper() != identifier
                    or identifier in rows):
                raise PrivateJobError("Invalid simulator inventory identity")
            rows[identifier] = (runtime, entry)
    return rows


def _trusted_simulators():
    approved = {}
    for candidate in sorted(Path("/Applications").glob("Xcode*.app/Contents/Developer")):
        developer = candidate.resolve(strict=True)
        if not re.fullmatch(r"/Applications/Xcode[^/]*\.app/Contents/Developer", str(developer)):
            continue
        tool = Path(_simulator_command(["/usr/bin/xcrun", "--find", "simctl"], str(developer)).decode().strip())
        resolved = tool.resolve(strict=True)
        if not resolved.is_relative_to(developer) or not resolved.is_file() or not os.access(resolved, os.X_OK):
            raise PrivateJobError("Simulator executable is outside the approved Xcode")
        approved[str(candidate)] = {"tool": str(resolved), "developer": str(developer),
                                    "before": set(_simulator_inventory(str(resolved), str(developer)))}
    if not approved:
        raise PrivateJobError("No trusted native simulator toolchain")
    return approved


def prepare_simulator_finalizer(source, workspace):
    path = source / "bundle-provenance.json"
    if not path.exists() and not path.is_symlink():
        return None
    provenance = _unique_private_json(_owned_bytes(path, 4 * 1024 ** 2))
    if not isinstance(provenance, dict) or "regular_simulator_cleanup_after_upload" not in provenance:
        return None
    if (provenance.get("regular_simulator_cleanup_after_upload") is not True
            or provenance.get("ci_suite") != "native-mobile-agent-smoke"
            or provenance.get("mobile_agent_mode") != "interactive"
            or not re.fullmatch(r"[a-f0-9]{40}", str(provenance.get("source_revision", "")))):
        raise PrivateJobError("Simulator finalization requires the exact opted-in regular suite")
    approved = _trusted_simulators()
    channel = workspace / "simulator-finalizer"
    channel.mkdir(mode=0o700)
    identity = channel.stat()
    return {"request": channel / "finalizer.json", "directory_identity": (identity.st_dev, identity.st_ino),
            "approved": approved, "source_revision": provenance["source_revision"]}


def simulator_cleanup_intent(context, output, exit_code):
    """Archive intent before upload; completion is witnessed separately afterward."""
    channel = context["request"].parent
    identity = channel.lstat()
    if (not stat.S_ISDIR(identity.st_mode) or identity.st_uid != os.getuid()
            or stat.S_IMODE(identity.st_mode) != 0o700
            or (identity.st_dev, identity.st_ino) != context["directory_identity"]):
        raise PrivateJobError("Simulator finalizer directory identity changed")
    request = _unique_private_json(_owned_bytes(context["request"], 4096, private=True))
    if (not isinstance(request, dict) or set(request) != {"schema_version", "simulator_id", "developer_dir"}
            or type(request["schema_version"]) is not int or request["schema_version"] != 1
            or not isinstance(request["simulator_id"], str)
            or str(uuid.UUID(request["simulator_id"])).upper() != request["simulator_id"]
            or not isinstance(request["developer_dir"], str)
            or request["developer_dir"] not in context["approved"]):
        raise PrivateJobError("Invalid simulator finalizer request")
    trusted = context["approved"][request["developer_dir"]]
    identifier = request["simulator_id"]
    if identifier in trusted["before"]:
        raise PrivateJobError("Simulator existed before this job")
    state = _unique_private_json(_owned_bytes(output / "mobile-agent-evidence/native-build-state.json", 2 * 1024 ** 2))
    runtime = state.get("runtime", {}) if isinstance(state, dict) else {}
    if (state.get("simulator_id") != identifier or state.get("xcode", {}).get("developer_dir") != request["developer_dir"]
            or runtime.get("device_type") != "com.apple.CoreSimulator.SimDeviceType.iPhone-13-mini"
            or not str(runtime.get("identifier", "")).startswith("com.apple.CoreSimulator.SimRuntime.iOS-")):
        raise PrivateJobError("Simulator build ownership receipt differs")
    inventory = _simulator_inventory(trusted["tool"], trusted["developer"])
    if identifier in inventory:
        actual_runtime, entry = inventory[identifier]
        if (actual_runtime != runtime["identifier"] or entry.get("name") != "Atlas CI iPhone 13 mini"
                or entry.get("deviceTypeIdentifier") != runtime["device_type"]):
            raise PrivateJobError("Simulator live ownership receipt differs")
    archive_path, manifest_path = output / RETAINED_MEMBER, output / "native/native-audit-app-manifest.json"
    compiled = archive_path.exists() or archive_path.is_symlink() or manifest_path.exists() or manifest_path.is_symlink()
    artifact = None
    if compiled:
        report = _unique_private_json(_owned_bytes(output / "mobile-agent-evidence/run.json", 2 * 1024 ** 2))
        artifact = report.get("compiled_app_artifact") if isinstance(report, dict) else None
        raw_manifest = _owned_bytes(manifest_path, MAX_ARTIFACT_IDENTITY)
        manifest = _unique_private_json(raw_manifest)
        digest, size = _owned_bytes(archive_path, MAX_INPUT_ARTIFACT, hash_only=True)
        if (not isinstance(artifact, dict) or artifact.get("archive") != RETAINED_MEMBER
                or artifact.get("manifest") != "native/native-audit-app-manifest.json"
                or artifact.get("archive_bytes") != size or artifact.get("archive_sha256") != digest
                or artifact.get("manifest_bytes") != len(raw_manifest)
                or artifact.get("manifest_sha256") != hashlib.sha256(raw_manifest).hexdigest()
                or artifact.get("built_source_revision") != context["source_revision"]
                or not isinstance(manifest, dict) or manifest.get("kind") != REGULAR_ARTIFACT_KIND
                or manifest.get("built_source_revision") != context["source_revision"]
                or manifest.get("archive_sha256") != digest or manifest.get("archive_bytes") != size
                or manifest.get("compatibility", {}).get("bundle_id") != "io.evinsta.atlas"):
            raise PrivateJobError("Compiled regular app persistence identity differs")
    elif exit_code == 0:
        raise PrivateJobError("Successful regular run has no sealed app export")
    context.update(target=identifier, trusted=trusted, runtime=runtime)
    return {"schema_version": 1, "kind": "owned-simulator-cleanup-intent", **request,
            "created_during_job": True, "compiled_app_artifact": artifact,
            "cleanup_confirmed": False, "cleanup_requires_retained_r2_completion": True}


def cleanup_owned_simulator(context):
    trusted, identifier = context["trusted"], context["target"]
    inventory = _simulator_inventory(trusted["tool"], trusted["developer"])
    if identifier not in inventory:
        return
    runtime, entry = inventory[identifier]
    if (runtime != context["runtime"]["identifier"] or entry.get("name") != "Atlas CI iPhone 13 mini"
            or entry.get("deviceTypeIdentifier") != context["runtime"]["device_type"]):
        raise PrivateJobError("Simulator ownership changed before cleanup")
    # Shutdown is optional for an already stopped device. Deletion and absence
    # verification are the only successful cleanup receipt.
    try:
        _simulator_command([trusted["tool"], "shutdown", identifier], trusted["developer"], timeout=10)
    except (PrivateJobError, subprocess.TimeoutExpired):
        pass
    _simulator_command([trusted["tool"], "delete", identifier], trusted["developer"], timeout=15)
    if identifier in _simulator_inventory(trusted["tool"], trusted["developer"]):
        raise PrivateJobError("Owned simulator remains after deletion")


def run(broker: Broker, expected_sha256: str, timeout_seconds: int, temporary_root: Path,
        *, device_archive_budget: bool = False, simulator_smoke: bool = False) -> int:
    code, status = 1, "error"
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="private-native-job-", dir=temporary_root) as name:
        workspace = Path(name)
        workspace.chmod(0o700)
        output = workspace / "results"
        output.mkdir(mode=0o700)
        finalizer, cleanup_ready = None, False
        try:
            archive = workspace / "source.zip"
            public_phase("source-transfer", "started", started)
            broker.download(archive, expected_sha256)
            public_phase("source-transfer", "finished", started)
            source = workspace / "source"
            public_phase("source-integrity", "started", started)
            extract_source(archive, source)
            validate_execution_budget(source, timeout_seconds, device_archive_budget, simulator_smoke)
            finalizer = prepare_simulator_finalizer(source, workspace)
            public_phase("source-integrity", "finished", started)
            transport = read_artifact_transport(source)
            descriptor = read_artifact_descriptor(source)
            artifact = None
            if transport is not None:
                outer = workspace / "private-retained-input.zip"
                artifact = workspace / "private-input.zip"
                public_phase("artifact-restore", "started", started)
                broker.download_retained_artifact(outer, transport)
                extract_retained_artifact(outer, artifact, transport, source / ARTIFACT_IDENTITY)
                public_phase("artifact-restore", "finished", started)
            elif descriptor is not None:
                artifact = workspace / "private-input.zip"
                public_phase("artifact-restore", "started", started)
                broker.download_artifact(artifact, descriptor)
                public_phase("artifact-restore", "finished", started)
            code = execute_private(source, output, timeout_seconds, input_artifact=artifact, progress_started=started,
                                   broker=broker, source_sha256=expected_sha256,
                                   **({"simulator_finalizer": finalizer["request"]} if finalizer is not None else {}))
            public_phase("private-execution", "finished", started)
            status = "pass" if code == 0 else "fail"
        except BaseException as error:
            # The private log is the only place an error may contain job data.
            import traceback
            (output / "launcher-error.log").write_text(traceback.format_exc())
            diagnostic = getattr(error, "retained_diagnostic", None)
            if isinstance(diagnostic, dict):
                # Revalidate even internally attached data before retaining it.
                safe = {"stage": diagnostic.get("stage")}
                if safe["stage"] in RETAINED_DIAGNOSTIC_STAGES:
                    if type(diagnostic.get("http_status")) is int and 100 <= diagnostic["http_status"] <= 599:
                        safe["http_status"] = diagnostic["http_status"]
                    if (isinstance(diagnostic.get("worker_error"), str)
                            and diagnostic["worker_error"] in RETAINED_WORKER_ERRORS):
                        safe["worker_error"] = diagnostic["worker_error"]
                    if diagnostic.get("failure_category") in RETAINED_FAILURE_CATEGORIES:
                        safe["failure_category"] = diagnostic["failure_category"]
                    if isinstance(diagnostic.get("cf_ray"), str):
                        safe.update(retained_correlation({"CF-Ray": diagnostic["cf_ray"]}))
                    for key in ("expected_bytes", "written_bytes"):
                        value = diagnostic.get(key)
                        if type(value) is int and 0 <= value <= MAX_INPUT_ARTIFACT:
                            safe[key] = value
                    for key in ("content_length_matches", "sha256_header_matches", "digest_matches"):
                        if type(diagnostic.get(key)) is bool:
                            safe[key] = diagnostic[key]
                    (output / "launcher-diagnostic.json").write_text(json.dumps(safe, sort_keys=True))
            code, status = 1, "error"
        if finalizer is not None:
            try:
                intent = simulator_cleanup_intent(finalizer, output, code)
                cleanup_ready = True
            except BaseException as error:
                intent = {"schema_version": 1, "kind": "owned-simulator-cleanup-intent",
                          "cleanup_confirmed": False, "cleanup_requires_retained_r2_completion": True,
                          "handoff_valid": False, "error_type": type(error).__name__}
                code, status = 1, "error"
            intent_path = output / "launcher-simulator-cleanup-intent.json"
            descriptor = os.open(intent_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                json.dump(intent, stream, sort_keys=True)
        archive = workspace / "results.zip"
        public_phase("result-packaging", "started", started)
        result_archive(output, archive)
        public_phase("result-packaging", "finished", started)
        public_phase("result-upload", "started", started)
        try:
            receipt = broker.upload(archive, code, status, **({"require_retained_r2": True} if finalizer is not None else {}))
            if finalizer is not None and (not isinstance(receipt, dict) or receipt.get("result_storage") != "r2"
                    or receipt.get("retained") is not True
                    or receipt.get("archive_sha256") != _owned_bytes(archive, MAX_RESULT, hash_only=True)[0]):
                raise PrivateJobError("Durable result receipt differs from the private archive")
        except BaseException:
            if finalizer is not None:
                # Preserve sealed local bytes when remote durability is unknown.
                # A hosted runner's later teardown is outside this launcher's control.
                retained = temporary_root / ("private-native-unuploaded-" + str(uuid.uuid4()))
                retained.mkdir(mode=0o700)
                shutil.move(str(archive), retained / "results.zip")
                descriptor = os.open(retained / "cleanup-receipt.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "w") as stream:
                    json.dump({"schema_version": 1, "r2_completion_verified": False,
                               "cleanup_confirmed": False, "simulator_retained": True}, stream)
                public_phase("simulator-cleanup", "failed", started)
            raise
        public_phase("result-upload", "finished", started)
        if finalizer is not None:
            public_phase("simulator-cleanup", "started", started)
            try:
                if not cleanup_ready:
                    raise PrivateJobError("Simulator cleanup ownership was not established")
                cleanup_owned_simulator(finalizer)
            except BaseException:
                code = code or 1
                public_phase("simulator-cleanup", "failed", started)
            else:
                public_phase("simulator-cleanup", "finished", started)
    return code


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Run an authenticated private job without public job output.")
    parser.add_argument("--broker", required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--source-sha256", required=True)
    parser.add_argument("--timeout-seconds", type=int, default=3000)
    lane = parser.add_mutually_exclusive_group()
    lane.add_argument("--device-archive-budget", action="store_true",
                      help="Use the fixed extended envelope only for a verified archive-only device job.")
    lane.add_argument("--simulator-smoke", action="store_true",
                      help="Execute a verified simulator smoke bundle.")
    parser.add_argument("--verify-access", action="store_true",
                        help="Print allowlisted public OIDC identity fields and HEAD status; no private job execution.")
    parser.add_argument("--verify-source", action="store_true",
                        help="After successful access preflight, privately verify source bytes without unpacking or executing.")
    args = parser.parse_args(argv)
    try:
        def cancelled(_number, _frame):
            raise PrivateJobError("Job cancelled")
        signal.signal(signal.SIGTERM, cancelled)
        # Ordinary jobs keep their original envelope. The separate device
        # archive workflow grants only the exact, privately verified extension.
        if (args.device_archive_budget and args.timeout_seconds != 4200
                or not args.device_archive_budget and not 1 <= args.timeout_seconds <= 3000):
            raise PrivateJobError("Invalid job timeout")
        if args.verify_source and not args.verify_access:
            print(json.dumps({"stage": "preflight-context", "type": "InvalidContext"}))
            return 1
        transfer = Broker(args.broker, args.job)
        if args.verify_access:
            code = verify_access(transfer)
            if code or not args.verify_source:
                return code
            temporary = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
            return verify_source(transfer, args.source_sha256, temporary)
        temporary = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
        options = {"device_archive_budget": True} if args.device_archive_budget else {}
        if args.simulator_smoke:
            options["simulator_smoke"] = True
        code = run(transfer, args.source_sha256, args.timeout_seconds, temporary, **options)
    except BaseException:
        if args.verify_access:
            # Arguments contain only public launcher configuration, but avoid
            # rendering exception messages or URLs even for invalid context.
            print(json.dumps({"stage": "preflight-context", "type": "InvalidContext"}))
            return 1
        print("Private job could not complete. Inspect its private result channel.")
        return 1
    print("Private job " + ("passed" if code == 0 else "failed") + ". Reference: " + args.job)
    return 0 if code == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
