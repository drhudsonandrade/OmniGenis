"""Explicit paired-read alignment with bounded native execution and byte lineage.

Only operator-supplied resources matching the selected local profiles are used.
JSON result exports contain identities and technical assessments, never read names,
native stderr or operational paths. No default processing route is registered.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, replace
import errno
import fcntl
import hashlib
import io
import json
import math
import os
from pathlib import Path
import platform
import re
import selectors
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib

from .artifact_gate import verify_artifact_bytes
from .fastq_intake import (
    _Refused as _IntakeRefused,
    _snapshot_profile as _snapshot_intake_profile,
    validate_paired_fastq,
)

CAPABILITY_ID = "paired-read-alignment"
CAPABILITY_VERSION = "1.0.0"
PROFILE_ID = "paired-fastq-grch38-p14-bwa-mem2-v1"
EXECUTION_PROFILE_ID = "paired-fastq-alignment-v1"
REFERENCE_PROFILE_ID = "grch38-p14-ncbi-refseq-full-alignment-v1"
EXECUTOR_PROFILE_ID = "bwa-mem2-2.3-sse41-samtools-1.25-v1"
MAX_MATE_BYTES = 67108864
MAX_PAIRS = 100000
MAX_READ_BASES = 1000
MAX_SAM_BYTES = MAX_BAM_BYTES = 536870912
MAX_BAI_BYTES = 67108864
MAX_RESULT_BYTES = 65536
_MAX_PRIVATE_JSON_BYTES = 65536
_MAX_CLEANUP_ERRORS = 16
# Linux UAPI pidfd_send_signal(2), also usable on Python versions that
# forward flags but do not yet export the symbolic constant.
_PIDFD_SIGNAL_PROCESS_GROUP = getattr(signal, "PIDFD_SIGNAL_PROCESS_GROUP", 1 << 2)
MAX_HEADER_BYTES = 1048576
MAX_RECORD_BYTES = 16777216
MAX_DECODED_BYTES = 2147483648
MAX_MUTABLE_BYTES = 2147483648
MIN_FREE_BYTES = 8589934592
MAX_PARENT_RSS = 536870912
ROOT = Path(__file__).resolve().parents[2]
BGZF_EOF = bytes.fromhex("1f8b08040000000000ff0600424302001b0003000000000000000000")
INDEX_SUFFIXES = (".0123", ".amb", ".ann", ".bwt.2bit.64", ".pac")
CANONICAL_PG = b"@PG\tID:bwa-mem2\tPN:bwa-mem2\tVN:2.2.1"
PROFILE_FILES = {
    "alignment": ("resources/alignment-profiles/paired-fastq-grch38-p14-bwa-mem2-v1.json",
                  "1e9c3e2f9b58b451d7361ea3ba793ef4f381e19e60c2530e0a7c7d535f3467a5"),
    "execution": ("resources/execution-profiles/paired-fastq-alignment-v1.json",
                  "ccc2ede6da765ac766fb197960ab48fed594476c94d1a67b3cf8a5bb81683c85"),
    "executor": ("resources/executor-profiles/bwa-mem2-2.3-sse41-samtools-1.25-v1.json",
                 "7b2290a1d92b37bdd29b3126b0a1910f359dfb162aef12604914f921c28371f9"),
    "reference": ("resources/reference-profiles/grch38-p14-ncbi-refseq-full-alignment-v1.json",
                  "5f3a6f48f5645a9780d2ba3cfaa6a90c4b5f01d555b4a6b89a8567cbf143ba01"),
    "bom": ("resources/scientific-resource-bom/grch38-p14-ncbi-refseq-full-alignment-v1.json",
            "127e8be4a935dcc6d089d13a5dd492207546310bb7db9bef93ecfd07b6137e0e"),
}
SCHEMA_PATH = "schemas/paired-read-alignment-result.v1.schema.json"
SCHEMA_SHA256 = "48e09f0ae8a7176855f61d6e2d9c571f3e245a8f7e71efb45b8266bfa95d8448"
ARTIFACT_SCHEMA_SHA256 = "cbb32abed32b25392cc349f72cc9983d1e240b855c134c7f0dbaf3597db39d6a"
_EXECUTION = {"schema_version": "1.0.0", "execution_profile_id": EXECUTION_PROFILE_ID,
              "executor_id": "omnigenis.local-paired-alignment", "executor_version": "1.0.0",
              "deterministic": True}
_LIMITATIONS = (
    "One explicitly selected paired Illumina non-UMI PHRED33 alignment profile; inputs are bounded by the current FASTQ intake.",
    "Only the exact complete GRCh38.p14 RefSeq reference, five-file index, executor binaries and observed runtime library cohort are accepted.",
    "Engineering artifact conformance does not establish general mapping accuracy, whole-genome throughput, coverage or callability.",
    "Biological sample identity, variant calling and clinical validity are not assessed.",
    "BWA-MEM2 upstream issue 262 remains unresolved; bounded boundary and supplementary regression evidence does not establish general parity with BWA.",
    "No preprocessing, filtering, deduplication, GPU executor, automatic resource acquisition or hosted service is enabled.",
)
_PROVENANCE = (
    "https://github.com/samtools/hts-specs/blob/b5341fbb5181cc7811c10c741a682149ab0cccf8/SAMv1.tex",
    "https://github.com/bwa-mem2/bwa-mem2/tree/7aa5ff6c3330490e5629ab9b7327683d2dce02d6",
    "https://github.com/samtools/samtools/tree/1.25",
    "https://www.ncbi.nlm.nih.gov/assembly/GCF_000001405.40/",
)
_ASSESSMENTS = {
    "biological_sample_identity": "NOT_ASSESSED", "clinical_validity": "NOT_ASSESSED",
    "coordinate_order": "PASS", "coverage_callability": "NOT_ASSESSED",
    "declared_read_group_consistency": "PASS", "full_stream_integrity": "PASS",
    "index_consistency": "PASS", "input_accounting": "PASS", "reference_identity": "PASS",
    "variant_calling": "NOT_ASSESSED",
}
_CODES = frozenset((
    "invalid_input_profile", "input_intake_refused", "input_identity_changed",
    "unsupported_execution_profile", "executor_identity_mismatch", "executor_unavailable",
    "reference_identity_mismatch", "index_identity_mismatch", "unsafe_read_group",
    "resource_unavailable", "resource_limit_exceeded", "deadline_exceeded",
    "native_execution_failed", "malformed_output", "truncated_output", "output_checksum_error",
    "header_reference_mismatch", "record_out_of_bounds", "coordinate_order_mismatch",
    "primary_accounting_mismatch", "secondary_supplementary_accounting_mismatch",
    "index_validation_failed", "output_schema_failed", "promotion_failed",
))
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_TAG = re.compile(r"[A-Za-z][A-Za-z0-9]\Z")
_CIGAR = re.compile(rb"([1-9][0-9]{0,11})([MIDNSHP=X])")
_COMPLEMENT = bytes.maketrans(b"=ACMGRSVTWYHKDBN", b"=TGKCYSBAWRDMHVN")


class _Failure(ValueError):
    """Closed diagnostic: no native output, caller identifier or path."""

    def __init__(self, code: str):
        self.code = code if code in _CODES else "malformed_output"
        super().__init__(self.code)


def _require(condition, code):
    if not condition:
        raise _Failure(code)


def _finish_cleanup(initiating, failures):
    """Keep the first cancellation, then the body error, then the first close error."""
    if not failures:
        return
    selected = initiating
    for _, error in failures:
        if selected is None or (isinstance(error, (KeyboardInterrupt, SystemExit))
                                and not isinstance(selected, (KeyboardInterrupt, SystemExit))):
            selected = error
    try:
        notes = getattr(selected, "__notes__", [])
        if type(notes) is list:
            for stage, error in failures[:max(0, 8 - len(notes))]:
                selected.add_note(stage + ": " + type(error).__name__[:64])
    except (KeyboardInterrupt, SystemExit) as note_error:
        if not isinstance(selected, (KeyboardInterrupt, SystemExit)):
            raise note_error from selected
    except Exception:
        pass
    if selected is not initiating:
        if initiating is not None:
            raise selected from initiating
        raise selected


@contextmanager
def _owned_context(manager, stage, on_close_failure=None):
    """Exit an acquired file or selector without masking the operation it served."""
    value = manager.__enter__()
    initiating = None
    try:
        yield value
    except BaseException as error:
        initiating = error
        raise
    finally:
        try:
            if initiating is None:
                manager.__exit__(None, None, None)
            else:
                manager.__exit__(type(initiating), initiating, initiating.__traceback__)
        except BaseException as error:
            if on_close_failure is not None:
                on_close_failure(stage, error, initiating)
            _finish_cleanup(initiating, [(stage, error)])


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


def _sha(value):
    return hashlib.sha256(value).hexdigest()


def _capture_json(value, maximum, code):
    stack, nodes = [(value, 0)], 0
    while stack:
        item, depth = stack.pop()
        nodes += 1
        _require(nodes <= 16384 and depth <= 16, code)
        kind = type(item)
        if kind is dict:
            _require(len(item) <= 16384 and all(type(k) is str for k in item), code)
            stack.extend((k, depth + 1) for k in item)
            stack.extend((v, depth + 1) for v in item.values())
        elif kind is list:
            _require(len(item) <= 16384, code)
            stack.extend((v, depth + 1) for v in item)
        elif kind is str:
            _require(len(item) <= maximum, code)
        elif kind is int:
            _require(item.bit_length() <= 64, code)
        else:
            _require(kind is bool or item is None, code)
    chunks, total = [], 0
    encoder = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                               allow_nan=False)
    try:
        for chunk in encoder.iterencode(value):
            total += len(chunk)  # ensure_ascii makes character and byte counts equal.
            _require(total <= maximum, code)
            chunks.append(chunk.encode("ascii"))
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise _Failure(code) from None
    return b"".join(chunks)


def _capture_input_profile(input_profile):
    captured = _capture_json(input_profile, 4096, "invalid_input_profile")
    try:
        _snapshot_intake_profile(json.loads(captured))
    except _IntakeRefused:
        raise _Failure("invalid_input_profile") from None
    return captured


def _rss(pid=None):
    try:
        for line in Path(f"/proc/{pid or os.getpid()}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except (FileNotFoundError, ProcessLookupError):
        return 0
    if pid is not None:
        return 0  # A reaped or zombie child has no resident pages.
    raise _Failure("resource_unavailable")


def _remaining(deadline):
    _require(time.monotonic() < deadline, "deadline_exceeded")
    _require(_rss() <= MAX_PARENT_RSS, "resource_limit_exceeded")
    remaining = deadline - time.monotonic()
    _require(remaining > 0, "deadline_exceeded")
    return remaining


def _fingerprint(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _open_read(path, maximum, code):
    def opener(name, flags):
        return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)

    stream = None
    try:
        stream = open(path, "rb", opener=opener)
        st = os.fstat(stream.fileno())
        _require(stat.S_ISREG(st.st_mode) and 0 <= st.st_size <= maximum, code)
        return stream
    except BaseException as error:
        failure = _Failure(code) if isinstance(error, OSError) else error
        if stream is not None:
            try:
                stream.close()
            except BaseException as cleanup_error:
                try:
                    notes = getattr(failure, "__notes__", [])
                    if type(notes) is list and len(notes) < 8:
                        failure.add_note("_open_read.close: " + type(cleanup_error).__name__[:64])
                except BaseException:
                    pass
        if failure is error:
            raise
        raise failure from None


def _payload_pages(size, overhead=sys.getsizeof(b"")):
    page = os.sysconf("SC_PAGE_SIZE")
    return ((size + overhead + page - 1) // page) * page


def _read_bounded(path, maximum, code="malformed_output", *, deadline=None):
    with _open_read(path, maximum, code) as stream:
        before = _fingerprint(os.fstat(stream.fileno()))
        if deadline is None:
            raw = stream.read(maximum + 1)
        else:
            _require(0 <= before[2] <= maximum, code)
            _array_budget(sys.getsizeof(stream) + _payload_pages(before[2]), deadline)
            raw = stream.read(before[2])
        after = _fingerprint(os.fstat(stream.fileno()))
    _require(len(raw) <= maximum and len(raw) == before[2] and before == after
             and _fingerprint(Path(path).stat()) == after, code)
    return raw


def _verify_file_identity(path: Path, expected_sha256: str, expected_size: int,
                          deadline: float, code: str) -> dict:
    _require(type(expected_size) is int and expected_size >= 0
             and type(expected_sha256) is str and _SHA256.fullmatch(expected_sha256), code)
    with _open_read(path, expected_size, code) as stream:
        before = _fingerprint(os.fstat(stream.fileno()))
        _require(before[2] == expected_size, code)
        h, count = hashlib.sha256(), 0
        while True:
            _remaining(deadline)
            chunk = stream.read(1048576)
            if not chunk:
                break
            count += len(chunk)
            _require(count <= expected_size, code)
            h.update(chunk)
        after = _fingerprint(os.fstat(stream.fileno()))
    try:
        same_path = _fingerprint(Path(path).stat()) == after and not Path(path).is_symlink()
    except OSError:
        same_path = False
    _require(count == expected_size and h.hexdigest() == expected_sha256
             and before == after and same_path, code)
    return {"sha256": h.hexdigest(), "size_bytes": count, "fingerprint": before}


def _verify_bound_descriptor(fd, expected, deadline, code):
    _require(type(fd) is int and fd >= 0 and type(expected) is dict, code)
    wanted_sha, wanted_size = expected.get("sha256"), expected.get("size_bytes")
    _require(type(wanted_sha) is str and _SHA256.fullmatch(wanted_sha)
             and type(wanted_size) is int and wanted_size >= 0, code)
    try:
        observed = os.fstat(fd)
        before = _fingerprint(observed)
        _require(stat.S_ISREG(observed.st_mode) and before[2] == wanted_size, code)
        if "fingerprint" in expected:
            _require(before == expected["fingerprint"], code)
        h, count = hashlib.sha256(), 0
        while True:
            _remaining(deadline)
            chunk = os.pread(fd, min(1048576, wanted_size - count + 1), count)
            if not chunk:
                break
            count += len(chunk)
            _require(count <= wanted_size, code)
            h.update(chunk)
        after = _fingerprint(os.fstat(fd))
    except OSError:
        raise _Failure(code) from None
    _require(count == wanted_size and h.hexdigest() == wanted_sha and before == after, code)
    return {"sha256": h.hexdigest(), "size_bytes": count, "fingerprint": before}


def _load_profiles():
    result = {}
    for name, (path, expected) in PROFILE_FILES.items():
        raw = _read_bounded(ROOT / path, 262144, "unsupported_execution_profile")
        _require(_sha(raw) == expected, "unsupported_execution_profile")
        try:
            result[name] = json.loads(raw)
        except (ValueError, UnicodeError):
            raise _Failure("unsupported_execution_profile") from None
    _require(result["execution"] == _EXECUTION, "unsupported_execution_profile")
    _require(result["alignment"]["profile_id"] == PROFILE_ID
             and result["alignment"]["limitations"] == list(_LIMITATIONS)
             and result["alignment"]["provenance_refs"] == list(_PROVENANCE),
             "unsupported_execution_profile")
    return result


@dataclass(frozen=True, repr=False)
class AlignmentResources:
    reference_fasta: str | os.PathLike[str]
    reference_fai: str | os.PathLike[str]
    reference_dictionary: str | os.PathLike[str]
    bwa_index_prefix: str | os.PathLike[str]
    bwa_executable: str | os.PathLike[str]
    samtools_executable: str | os.PathLike[str]
    private_work_root: str | os.PathLike[str]


@dataclass(frozen=True, repr=False)
class PreparedAlignmentArtifact:
    artifact_id: str
    artifact_kind: str
    media_type: str
    content: bytes
    sha256: str
    size_bytes: int
    producer_execution_profile_id: str
    parent_artifact_ids: tuple[str, ...]

    def to_manifest(self):
        return {"schema_version": "1.0.0", "artifact_id": self.artifact_id,
                "artifact_kind": self.artifact_kind, "media_type": self.media_type,
                "sha256": self.sha256, "size_bytes": self.size_bytes,
                "producer_execution_profile_id": self.producer_execution_profile_id,
                "parent_artifact_ids": list(self.parent_artifact_ids)}


@dataclass(frozen=True, repr=False)
class PairedReadAlignmentResult:
    _canonical_json: bytes
    artifacts: tuple[PreparedAlignmentArtifact, ...]

    def __post_init__(self):
        _require(type(self._canonical_json) is bytes and len(self._canonical_json) <= MAX_RESULT_BYTES
                 and type(self.artifacts) is tuple, "promotion_failed")
        payload = json.loads(self._canonical_json)
        _require(type(payload) is dict, "promotion_failed")
        valid = payload.get("canonical_status") == "VALID"
        _require((valid and len(self.artifacts) == 2) or (not valid and not self.artifacts), "promotion_failed")
        _require(self._canonical_json == _capture_json(
            payload, MAX_RESULT_BYTES, "output_schema_failed" if valid else "promotion_failed"),
            "promotion_failed")
        if valid:
            # Saved results enter through the same structural and arithmetic
            # boundary as newly produced results. Refusals remain constructible
            # when validation itself is unavailable.
            _validate_export(payload)
            accepted = payload["canonical_payload"]["accepted_alignment"]
            _validate_accounting(accepted)
            _require(payload["raw_artifact_refs"] == [
                accepted["bam_artifact"]["artifact_id"], accepted["bai_artifact"]["artifact_id"]],
                "promotion_failed")
            for artifact, key in zip(self.artifacts, ("bam_artifact", "bai_artifact")):
                _require(type(artifact) is PreparedAlignmentArtifact and type(artifact.content) is bytes
                         and artifact.to_manifest() == accepted[key]
                         and verify_artifact_bytes(artifact.to_manifest(), artifact.content).passed,
                         "promotion_failed")
            _require(self.artifacts[0].parent_artifact_ids == tuple(_parent_ids(accepted))
                     and self.artifacts[1].parent_artifact_ids == (self.artifacts[0].artifact_id,),
                     "promotion_failed")
        else:
            # The fixed refusal contract is checkable without disk access, even
            # after an exhausted deadline or unavailable schema validator.
            canonical_payload = payload.get("canonical_payload")
            _require(type(canonical_payload) is dict, "promotion_failed")
            diagnostics = canonical_payload.get("diagnostics")
            _require(type(diagnostics) is list and len(diagnostics) == 1
                     and type(diagnostics[0]) is dict, "promotion_failed")
            code = diagnostics[0].get("code")
            _require(type(code) is str and code in _CODES
                     and payload == _payload(code=code), "promotion_failed")

    @property
    def is_valid(self):
        return bool(self.artifacts)

    def to_dict(self):
        return json.loads(self._canonical_json)


def _payload(accepted=None, code=None):
    return {
        "capability_id": CAPABILITY_ID, "capability_version": CAPABILITY_VERSION,
        "canonical_status": "VALID" if accepted is not None else "INVALID",
        "canonical_payload": {"schema_version": "1.0.0", "profile_id": PROFILE_ID,
                              "accepted_alignment": accepted,
                              "diagnostics": [] if accepted is not None else [{"code": code}]},
        "availability": "AVAILABLE", "limitations": list(_LIMITATIONS),
        "executor_id": "omnigenis.local-paired-alignment", "executor_version": "1.0.0",
        "adapter_version": "1.0.0", "model_id": None, "resource_release": "GCF_000001405.40",
        "reference_bundle": REFERENCE_PROFILE_ID, "execution_profile": EXECUTION_PROFILE_ID,
        "raw_artifact_refs": [] if accepted is None else [
            accepted["bam_artifact"]["artifact_id"], accepted["bai_artifact"]["artifact_id"]],
        "provenance_refs": list(_PROVENANCE),
    }


def _validate_export(payload, *, deadline=None):
    try:
        _capture_json(payload, MAX_RESULT_BYTES, "output_schema_failed")
        if deadline is not None:
            _remaining(deadline)
        raw = _read_bounded(ROOT / SCHEMA_PATH, 262144, "output_schema_failed")
        _require(_sha(raw) == SCHEMA_SHA256, "output_schema_failed")
        schema = json.loads(raw)
        nodes = [schema]
        while nodes:
            node = nodes.pop()
            if type(node) is dict:
                if "$ref" in node:
                    _require(type(node["$ref"]) is str and node["$ref"].startswith("#/$defs/"),
                             "output_schema_failed")
                nodes.extend(node.values())
            elif type(node) is list:
                nodes.extend(node)
        from importlib import metadata
        try:
            validator_version = metadata.version("jsonschema")
        except Exception:
            raise _Failure("resource_unavailable") from None
        _require(validator_version == "4.10.3", "resource_unavailable")
        from jsonschema import Draft202012Validator
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema).validate(payload)
        if deadline is not None:
            _remaining(deadline)
        artifact_raw = _read_bounded(ROOT / "schemas/artifact-manifest.v1.schema.json", 4096, "output_schema_failed")
        _require(_sha(artifact_raw) == ARTIFACT_SCHEMA_SHA256, "output_schema_failed")
        artifact_schema = json.loads(artifact_raw)
        accepted = payload["canonical_payload"]["accepted_alignment"]
        if accepted is not None:
            counts = accepted["accounting"]
            _require(counts["no_coordinate"] <= counts["primary_unmapped"]
                     + counts["nonprimary_union"], "output_schema_failed")
            for key in ("bam_artifact", "bai_artifact"):
                artifact = accepted[key]
                Draft202012Validator(artifact_schema).validate(artifact)
                _require(artifact["artifact_id"] == artifact["artifact_kind"].lower()
                         + ":sha256:" + artifact["sha256"], "output_schema_failed")
    except _Failure:
        raise
    except ImportError:
        raise _Failure("resource_unavailable") from None
    except Exception:
        raise _Failure("output_schema_failed") from None


def _refusal(code, *, initiating_error=None, validate_export=True, deadline=None):
    _require(code in _CODES, "malformed_output")
    payload = _payload(code=code)
    try:
        if validate_export:
            _validate_export(payload, deadline=deadline)
    except _Failure as validation_failure:
        if initiating_error is None:
            payload = _payload(code=validation_failure.code)
        else:
            try:
                notes = getattr(initiating_error, "__notes__", [])
                if type(notes) is list and len(notes) < 8:
                    initiating_error.add_note("_refusal.validation: " + validation_failure.code)
            except Exception:
                pass
    return PairedReadAlignmentResult(_canonical(payload), ())


@dataclass(repr=False)
class _InputSnapshot:
    profile_json: bytes
    input_profile_sha256: str
    pair_count: int
    r1_path: Path
    r2_path: Path
    fds: tuple[int, int]
    identities: tuple[dict, dict]
    expected_reads: Counter
    source_reads: dict
    ordered_reads: tuple

    def close(self):
        owned_fds, self.fds = self.fds, ()
        failure, notes = None, []
        for fd in dict.fromkeys(owned_fds):
            try:
                os.close(fd)
            except BaseException as error:
                if failure is None or (isinstance(error, (KeyboardInterrupt, SystemExit))
                                       and not isinstance(failure, (KeyboardInterrupt, SystemExit))):
                    failure = error
                if len(notes) < 8:
                    notes.append("_InputSnapshot.close: " + type(error).__name__[:64])
        target = failure
        if target is not None:
            try:
                retained = getattr(target, "__notes__", [])
                if type(retained) is list:
                    for note in notes[:max(0, 8 - len(retained))]:
                        target.add_note(note)
            except BaseException:
                pass
        if failure is not None:
            raise failure


class _Tee:
    def __init__(self, data, output, descriptor, deadline):
        self.source, self.output, self.fd, self.deadline = io.BytesIO(data), output, descriptor, deadline
        self.failure = None

    def read(self, count):
        try:
            _remaining(self.deadline)
            part = self.source.read(count)
            try:
                self.output.write(part)
                view = memoryview(part)
                while view:
                    written = os.write(self.fd, view)
                    _require(written > 0, "resource_unavailable")
                    view = view[written:]
            except OSError:
                raise _Failure("resource_unavailable") from None
            return part
        except _Failure as error:
            self.failure = error
            raise


def _snapshot_inputs(r1: bytes, r2: bytes, input_profile: dict,
                     workspace: Path, deadline: float) -> _InputSnapshot:
    _require(type(r1) is bytes and type(r2) is bytes
             and len(r1) <= MAX_MATE_BYTES and len(r2) <= MAX_MATE_BYTES, "input_intake_refused")
    profile_json = _capture_input_profile(input_profile)
    profile = json.loads(profile_json)
    fds, paths = [], (workspace / "input-r1.fastq", workspace / "input-r2.fastq")
    try:
        for name in ("alignment-input-r1", "alignment-input-r2"):
            fds.append(os.memfd_create(name, os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING))
        files, snapshot_error = [], None
        try:
            files.append(paths[0].open("xb"))
            files.append(paths[1].open("xb"))
            left, right = files
            os.chmod(paths[0], 0o600)
            os.chmod(paths[1], 0o600)
            streams = (_Tee(r1, left, fds[0], deadline), _Tee(r2, right, fds[1], deadline))
            intake = validate_paired_fastq(*streams, profile)
            for stream in streams:
                if stream.failure is not None:
                    raise stream.failure
            if not intake.is_valid:
                native_code = intake.to_dict()["canonical_payload"]["diagnostics"][0]["code"]
                raise _Failure("invalid_input_profile" if native_code == "invalid_profile" else "input_intake_refused")
            try:
                left.flush()
                right.flush()
                os.fsync(left.fileno())
                os.fsync(right.fileno())
            except OSError:
                raise _Failure("resource_unavailable") from None
        except BaseException as error:
            snapshot_error = error
            raise
        finally:
            failures = []
            for stream in reversed(files):
                try:
                    stream.close()
                except BaseException as error:
                    failures.append(("_snapshot_inputs.stream", error))
            _finish_cleanup(snapshot_error, failures)
        accepted = intake.to_dict()["canonical_payload"]["accepted_pair"]
        _require(accepted["input_profile_sha256"] == _sha(profile_json), "input_identity_changed")
        seals = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
        identities = []
        for i, (data, path) in enumerate(zip((r1, r2), paths)):
            fcntl.fcntl(fds[i], fcntl.F_ADD_SEALS, seals)
            _require(fcntl.fcntl(fds[i], fcntl.F_GET_SEALS) & seals == seals, "input_identity_changed")
            os.lseek(fds[i], 0, os.SEEK_SET)
            os.chmod(path, 0o400)
            identity = _verify_file_identity(path, _sha(data), len(data), deadline, "input_identity_changed")
            _require(accepted["r1" if i == 0 else "r2"] ==
                     {"content_sha256": identity["sha256"], "size_bytes": identity["size_bytes"]},
                     "input_identity_changed")
            identities.append(identity)
        expected, source, ordered = Counter(), defaultdict(set), [[], []]
        pointer = struct.calcsize("@P")
        row_storage = 3 * sys.getsizeof(()) + 8 * pointer + sys.getsizeof(accepted["pair_count"] * 2)
        source_set_bytes = sys.getsizeof(set())
        for mate, data in enumerate((r1, r2), 1):
            stream = io.BytesIO(data)
            while True:
                _remaining(deadline)
                header = stream.readline(4097)
                if not header:
                    break
                seq, separator, qual = (stream.readline(4097) for _ in range(3))
                qname = header.rstrip(b"\r\n").split(b" ", 1)[0][1:]
                seq, qual = seq.rstrip(b"\r\n"), qual.rstrip(b"\r\n")
                _require(separator.rstrip(b"\r\n") == b"+" and 0 < len(seq) <= MAX_READ_BASES
                         and len(seq) == len(qual) and 0 < len(qname) <= 254, "input_identity_changed")
                # Current read bytes and old containers remain live. Admit the
                # row/key/value tuples, count, and possible replacement storage
                # before any insertion; the largest set also covers a new key.
                list_growth = sys.getsizeof(ordered[mate - 1]) + 2 * (len(ordered[mate - 1]) + 1) * pointer
                _array_budget(_payload_pages(row_storage)
                              + 4 * _payload_pages(sys.getsizeof(expected))
                              + 4 * _payload_pages(sys.getsizeof(source))
                              + 4 * _payload_pages(source_set_bytes)
                              + _payload_pages(list_growth), deadline)
                row = (qname, mate, seq, qual)
                expected[row] += 1
                ordered[mate - 1].append(row)
                variants = source[(qname, mate)]
                variants.add((seq, qual))
                source_set_bytes = max(source_set_bytes, sys.getsizeof(variants))
        _require(sum(expected.values()) == accepted["pair_count"] * 2
                 and all(len(rows) == accepted["pair_count"] for rows in ordered), "input_identity_changed")
        value_bytes, largest_value = 0, 0
        _remaining(deadline)
        for variants in source.values():
            value_bytes += sys.getsizeof(()) + len(variants) * pointer
            largest_value = max(largest_value, len(variants))
        ordered_bytes = sys.getsizeof(()) + accepted["pair_count"] * 2 * pointer
        sort_bytes = sys.getsizeof([]) + (largest_value + 1) * pointer
        # The source sets and both mate lists remain live. Admit the new map
        # and value tuples, sorting storage, and transient ordered-tuple growth.
        _array_budget(2 * _payload_pages(sys.getsizeof(source))
                      + _payload_pages(value_bytes) + 2 * _payload_pages(sort_bytes)
                      + 3 * _payload_pages(ordered_bytes), deadline)
        return _InputSnapshot(profile_json, accepted["input_profile_sha256"], accepted["pair_count"],
                              paths[0], paths[1], tuple(fds), tuple(identities),
                              expected, {k: tuple(sorted(v)) for k, v in source.items()},
                              tuple(row for pair in zip(*ordered) for row in pair))
    except BaseException as initiating:
        failures = []
        for fd in fds:
            try:
                os.close(fd)
            except BaseException as error:
                failures.append(("_snapshot_inputs.memfd", error))
        _finish_cleanup(initiating, failures)
        raise


def _verify_snapshot(snapshot, deadline):
    seals = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
    for fd, path, expected in zip(snapshot.fds, (snapshot.r1_path, snapshot.r2_path), snapshot.identities):
        _remaining(deadline)
        actual = _verify_file_identity(path, expected["sha256"], expected["size_bytes"], deadline,
                                      "input_identity_changed")
        _require(actual == expected and fcntl.fcntl(fd, fcntl.F_GET_SEALS) & seals == seals
                 and os.fstat(fd).st_size == expected["size_bytes"], "input_identity_changed")
        digest = hashlib.sha256()
        offset = 0
        while offset < expected["size_bytes"]:
            part = os.pread(fd, min(65536, expected["size_bytes"] - offset), offset)
            _require(part, "input_identity_changed")
            digest.update(part)
            offset += len(part)
        _require(digest.hexdigest() == expected["sha256"], "input_identity_changed")


def _read_group(snapshot):
    profile = json.loads(snapshot.profile_json)
    values = {"ID": profile["declared_read_group_id"], "SM": profile["declared_sample_id"], "PL": "ILLUMINA"}
    _require(all(type(v) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", v)
                 for v in values.values()), "unsafe_read_group")
    return values


@dataclass(frozen=True)
class _CommandLimits:
    address_space_bytes: int
    rss_bytes: int
    wall_seconds: int
    stdout_bytes: int
    stderr_bytes: int
    file_bytes: int
    disk_bytes: int = MAX_MUTABLE_BYTES
    free_disk_bytes: int = MIN_FREE_BYTES


def _owned_size(root, *, index_view=None):
    _require(index_view is None or type(index_view) in (_IndexView, _NativeWorkspaceProbe),
             "resource_limit_exceeded")
    allowed_links = {} if index_view is None else index_view.allowed_links(root)

    def refuse_scan(error):
        raise _Failure("resource_limit_exceeded") from error

    total = 0
    for directory, dirs, files in os.walk(root, onerror=refuse_scan, followlinks=False):
        _require(all(not (Path(directory) / name).is_symlink() for name in dirs), "resource_limit_exceeded")
        for name in files:
            path = Path(directory) / name
            try:
                st = path.lstat()
            except FileNotFoundError:
                continue  # A native temporary file may disappear after os.walk.
            if stat.S_ISLNK(st.st_mode):
                _require(path in allowed_links, "resource_limit_exceeded")
                target, fd, expected_fd, expected_link = allowed_links[path]
                _require(_fingerprint(st) == expected_link and os.readlink(path) == target
                         and _fingerprint(os.fstat(fd)) == expected_fd, "index_identity_mismatch")
            else:
                _require(stat.S_ISREG(st.st_mode), "resource_limit_exceeded")
            total += st.st_size
    return total


def _private_json(path, value, *, replace=False, deadline=None):
    raw = _canonical(value) + b"\n"
    _require(len(raw) <= _MAX_PRIVATE_JSON_BYTES, "resource_limit_exceeded")
    target = path.with_name(path.name + ".replacement") if replace else path
    def opener(name, flags):
        return os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)

    if deadline is not None:
        _remaining(deadline)
    # An unbuffered close cannot flush pending diagnostic bytes after refusal
    # admission has expired. Each storage operation is admitted separately.
    with _owned_context(open(target, "wb", buffering=0, opener=opener), "private_json.close") as stream:
        remaining = memoryview(raw)
        while remaining:
            if deadline is not None:
                _remaining(deadline)
            written = stream.write(remaining)
            _require(type(written) is int and written > 0, "resource_unavailable")
            remaining = remaining[written:]
        if deadline is not None:
            _remaining(deadline)
        stream.flush()
        if deadline is not None:
            _remaining(deadline)
        os.fsync(stream.fileno())
    if replace:
        if deadline is not None:
            _remaining(deadline)
        os.replace(target, path)


def _refusal_budget_available(deadline):
    if deadline is None:
        return False
    try:
        return time.monotonic() < deadline
    except Exception:
        return False


def _store_command_receipt(path, receipt, deadline):
    if receipt["status"] != "PASS":
        if _refusal_budget_available(deadline):
            _private_json(path, receipt, deadline=deadline)
        return

    failure = None

    def remember(error):
        nonlocal failure
        if failure is None:
            failure = error
            return
        if isinstance(error, (KeyboardInterrupt, SystemExit)) and not isinstance(failure, (KeyboardInterrupt, SystemExit)):
            failure, error = error, failure
        failure.add_note("_run_native.receipt: " + type(error).__name__)

    def attempt(action, *args, **kwargs):
        try:
            action(*args, **kwargs)
        except BaseException as error:
            remember(error)
            return False
        return True

    directory = held = identity = None
    try:
        # Keep unconfirmed PASS bytes outside the canonical path through fsync.
        directory = tempfile.TemporaryDirectory(prefix=".command-receipt-", dir=path.parent)
        pending = Path(directory.name) / path.name
        _remaining(deadline)
        _private_json(pending, receipt)
        _remaining(deadline)
        held = pending.open("r+b", buffering=0)
        identity = os.fstat(held.fileno())
        os.link(pending, path)  # Publish exclusively, retaining the writable inode.
    except BaseException as error:
        remember(error)
    if directory is not None:
        attempt(directory.cleanup)
    if failure is None:
        attempt(_remaining, deadline)
    if held is not None:
        if failure is not None and _refusal_budget_available(deadline):
            attempt(held.truncate, 0)
        if not attempt(held.close) and not held.closed:
            # The stream still owns this descriptor after the interrupted close.
            if _refusal_budget_available(deadline):
                attempt(held.truncate, 0)
            attempt(held.close)
    if failure is None and attempt(_remaining, deadline):
        return

    def published_inode():
        try:
            return identity is not None and os.path.samestat(identity, path.lstat())
        except FileNotFoundError:
            return False
        except BaseException as error:
            remember(error)
            return False

    owned = published_inode()
    # The caller always receives the failed outcome. A canonical diagnostic may
    # remain stale if the deadline prevents rewriting it; it cannot qualify an
    # alignment without a successful API result and matching terminal seal.
    receipt["status"] = "FAIL"
    receipt["diagnostic"] = failure.code if isinstance(failure, _Failure) else "native_execution_failed"
    if (owned or isinstance(failure, _Failure)) and _refusal_budget_available(deadline):
        if (not attempt(_private_json, path, receipt, replace=owned, deadline=deadline)
                and _refusal_budget_available(deadline) and published_inode()):
            # Replacing, unlinking and truncating have independent failure modes.
            if not attempt(path.unlink) and published_inode():
                try:
                    with path.open("r+b", buffering=0) as stream:
                        if os.path.samestat(identity, os.fstat(stream.fileno())):
                            stream.truncate(0)
                except BaseException as error:
                    remember(error)
    raise failure


def _group_usage(pgid):
    rss, cpu, members = 0, 0.0, []
    ticks = os.sysconf("SC_CLK_TCK")
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            pid = int(name)
            if os.getpgid(pid) != pgid:
                continue
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            if int(fields[2]) != pgid:
                continue
            members.append(pid)
            rss += _rss(pid)
            cpu += (int(fields[11]) + int(fields[12])) / ticks
        except (FileNotFoundError, ProcessLookupError):
            continue
    return rss, cpu, members


def _signal_group(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


_NATIVE_BOOTSTRAP = (
    "import math,os,resource,select,signal,sys,time\n"
    "cutoff=float(os.environ.pop('OMNIGENIS_NATIVE_DEADLINE'))\n"
    "with os.fdopen(int(os.environ.pop('OMNIGENIS_NATIVE_READY_FD')),'wb',buffering=0) as ready:\n"
    " if os.getpgrp()!=os.getpid() or os.getsid(0)!=os.getpid():raise SystemExit(125)\n"
    " if time.monotonic()>=cutoff:raise SystemExit(124)\n"
    " if ready.write(b'R')!=1:raise SystemExit(125)\n"
    "with os.fdopen(int(os.environ.pop('OMNIGENIS_NATIVE_START_FD')),'rb',buffering=0) as gate:\n"
    " poll=select.poll();poll.register(gate,select.POLLIN)\n"
    " left=cutoff-time.monotonic()\n"
    " if left<=0 or not poll.poll(math.ceil(left*1000)) or time.monotonic()>=cutoff:raise SystemExit(124)\n"
    " if gate.read(1)!=b'1':raise SystemExit(125)\n"
    "cpu,address_space,cpu_seconds,file_bytes=map(int,sys.argv[1:5])\n"
    "os.sched_setaffinity(0,{cpu})\n"
    "resource.setrlimit(resource.RLIMIT_AS,(address_space,address_space))\n"
    "resource.setrlimit(resource.RLIMIT_CPU,(cpu_seconds,cpu_seconds))\n"
    "resource.setrlimit(resource.RLIMIT_FSIZE,(file_bytes,file_bytes))\n"
    "resource.setrlimit(resource.RLIMIT_CORE,(0,0))\n"
    "for name in ('SIGPIPE','SIGXFZ','SIGXFSZ'):\n"
    " value=getattr(signal,name,None)\n"
    " if value is not None:signal.signal(value,signal.SIG_DFL)\n"
    "if sys.argv[5]=='trace':\n"
    " import ctypes\n"
    " libc=ctypes.CDLL(None,use_errno=True)\n"
    " libc.ptrace.restype=ctypes.c_long\n"
    " libc.ptrace.argtypes=(ctypes.c_uint,ctypes.c_int,ctypes.c_void_p,ctypes.c_void_p)\n"
    " if libc.ptrace(0,0,None,None)!=0:raise SystemExit(126)\n"
    "if time.monotonic()>=cutoff:raise SystemExit(124)\n"
    "os.execv(sys.argv[6],sys.argv[6:])\n"
)



@dataclass(frozen=True, repr=False)
class _RuntimeGuard:
    """Exact admitted images for one scientific executor command."""
    loader_fd: int
    executable_fd: int
    executable: dict
    libraries: tuple
    profile_digest: str


def _wait_terminal_pidfd(pidfd, expected_pid, flags):
    """Consume this Linux x86-64 child's terminal status and kernel rusage."""
    import ctypes
    import resource
    _require(pidfd is not None and sys.platform == "linux" and platform.machine() == "x86_64"
             and ctypes.sizeof(ctypes.c_long) == 8, "native_execution_failed")
    # On this ABI siginfo_t is 128 bytes with its SIGCHLD payload at offset 16.
    # struct rusage contains two (seconds, microseconds) pairs and 14 longs.
    siginfo = (ctypes.c_long * 16)()
    rusage = (ctypes.c_long * 18)()
    syscall = ctypes.CDLL(None, use_errno=True).syscall
    syscall.restype = ctypes.c_long
    # __NR_waitid on x86-64. Python's os.waitid omits the fifth argument.
    result = syscall(247, os.P_PIDFD, pidfd, ctypes.byref(siginfo), flags | os.WEXITED, ctypes.byref(rusage))
    if result == -1:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    signo, _, code, pid, _, value = struct.unpack_from("=iii4xiii", siginfo)
    _require(result == 0, "native_execution_failed")
    if pid == 0 and flags & os.WNOHANG and signo == 0:
        return 0, 0, None
    _require(signo == signal.SIGCHLD and pid == expected_pid and
             code in (os.CLD_EXITED, os.CLD_KILLED, os.CLD_DUMPED), "native_execution_failed")
    status = value << 8 if code == os.CLD_EXITED else value | (0x80 if code == os.CLD_DUMPED else 0)
    usage = resource.struct_rusage((rusage[0] + rusage[1] / 1e6, rusage[2] + rusage[3] / 1e6,
                                    *rusage[4:]))
    return pid, status, usage


class _RuntimeTrace:
    """Collect image identities at kernel stops, including brief commands."""
    _WALL = 0x40000000
    _WNOTHREAD = 0x20000000
    leader_wait_started = False
    leader_wait_result = None
    leader_pin = None  # Borrowed from the command supervisor through retirement.
    _OPTIONS = 1 | 2 | 4 | 8 | 16 | 0x100000
    _ARCH = 0xC000003E

    def __init__(self, guard, deadline):
        import ctypes
        _require(type(guard) is _RuntimeGuard, "executor_identity_mismatch")
        self.guard, self.deadline, self.ctypes = guard, deadline, ctypes
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.libc.ptrace.restype = ctypes.c_long
        self.libc.ptrace.argtypes = (ctypes.c_uint, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
        self.required = {r["soname"]: r for r in guard.libraries}
        _require(len(self.required) == len(guard.libraries)
                 and "ld-linux-x86-64.so.2" in self.required, "executor_identity_mismatch")
        self.expected = {**self.required, "executable": guard.executable}
        self.images, self.pending, self.tids = {}, {}, set()
        self.owned_tids = set()
        self.new_tids, self.seen = set(), set()
        self.leader, self.leader_exit, self.leader_usage = None, None, None
        self.initial = self.threaded = self.complete = False
        self.mapping_events = self.created_tracees = 0

    def _ptrace(self, request, tid, addr=0, data=0):
        self.ctypes.set_errno(0)
        answer = self.libc.ptrace(request, tid, addr, data)
        _require(answer != -1 or self.ctypes.get_errno() == 0, "executor_unavailable")
        return answer

    def _maps(self, tid):
        with _open_read(Path(f"/proc/{tid}/maps"), 1048576, "executor_identity_mismatch") as stream:
            raw = stream.read(1048577)
        _require(len(raw) <= 1048576, "executor_identity_mismatch")
        rows = []
        for line in raw.decode("ascii", "surrogateescape").splitlines():
            fields = line.split(None, 5)
            _require(len(fields) >= 5, "executor_identity_mismatch")
            span, perms, offset, device, inode = fields[:5]
            lo, hi = (int(v, 16) for v in span.split("-"))
            major, minor = (int(v, 16) for v in device.split(":"))
            _require(lo < hi and len(perms) == 4, "executor_identity_mismatch")
            rows.append((lo, hi, perms, int(offset, 16),
                         (os.makedev(major, minor), int(inode)),
                         fields[5] if len(fields) == 6 else ""))
        return rows

    def _hash_fd(self, fd):
        before = _fingerprint(os.fstat(fd))
        _require(stat.S_ISREG(os.fstat(fd).st_mode)
                 and before[2] in {r["size_bytes"] for r in self.expected.values()},
                 "executor_identity_mismatch")
        h, offset = hashlib.sha256(), 0
        while offset < before[2]:
            _remaining(self.deadline)
            part = os.pread(fd, min(1048576, before[2] - offset), offset)
            _require(part, "executor_identity_mismatch")
            h.update(part)
            offset += len(part)
        _require(_fingerprint(os.fstat(fd)) == before, "executor_identity_mismatch")
        matches = [name for name, row in self.expected.items()
                   if row["size_bytes"] == before[2] and row["sha256"] == h.hexdigest()]
        _require(len(matches) == 1, "executor_identity_mismatch")
        return before, matches[0]

    def _image(self, tid, fd):
        opened = os.open(f"/proc/{tid}/fd/{fd}", os.O_RDONLY | os.O_CLOEXEC)
        try:
            st = os.fstat(opened)
            _require(stat.S_ISREG(st.st_mode), "executor_identity_mismatch")
            key, identity = (st.st_dev, st.st_ino), _fingerprint(st)
            if key in self.images:
                _require(self.images[key][1] == identity, "executor_identity_mismatch")
                return key, identity, self.images[key][2]
            if os.pread(opened, 4, 0) != b"\x7fELF":
                return key, identity, None
            _require(not self.threaded, "executor_identity_mismatch")
            identity, name = self._hash_fd(opened)
            _require(not any(row[2] == name for row in self.images.values()),
                     "executor_identity_mismatch")
            if name in ("executable", "ld-linux-x86-64.so.2"):
                held = self.guard.executable_fd if name == "executable" else self.guard.loader_fd
                held_stat = os.fstat(held)
                _require(key == (held_stat.st_dev, held_stat.st_ino), "executor_identity_mismatch")
            self.images[key] = (opened, identity, name)
            opened = None
            return key, identity, name
        finally:
            if opened is not None:
                os.close(opened)

    def _initial_maps(self, tid):
        held = os.fstat(self.guard.loader_fd)
        loader_key = (held.st_dev, held.st_ino)
        fd = os.dup(self.guard.loader_fd)
        try:
            identity, name = self._hash_fd(fd)
            _require(name == "ld-linux-x86-64.so.2", "executor_identity_mismatch")
            self.images[loader_key] = (fd, identity, name)
            fd = None
            found = False
            for _, _, perms, _, key, label in self._maps(tid):
                if key[1]:
                    _require(key == loader_key, "executor_identity_mismatch")
                    found = True
                elif "x" in perms:
                    _require(label in ("[vdso]", "[vsyscall]"), "executor_identity_mismatch")
            _require(found, "executor_identity_mismatch")
            self.seen.add(name)
        finally:
            if fd is not None:
                os.close(fd)

    def _range(self, tid, start, length, *, key=None, offset=None, executable=False):
        end, cursor = start + length, start
        _require(0 < length and start < end <= 2**64, "executor_identity_mismatch")
        for lo, hi, perms, file_offset, mapped_key, _ in self._maps(tid):
            if hi <= cursor or lo >= end:
                continue
            _require(lo <= cursor, "executor_identity_mismatch")
            if key is not None:
                _require(mapped_key == key and file_offset + cursor - lo == offset + cursor - start,
                         "executor_identity_mismatch")
            if executable:
                _require(mapped_key in self.images, "executor_identity_mismatch")
            cursor = min(hi, end)
            if cursor == end:
                return
        raise _Failure("executor_identity_mismatch")

    def _audit_executable_maps(self, tid):
        for _, _, perms, _, key, label in self._maps(tid):
            if "x" in perms:
                _require(key in self.images or
                         (not key[1] and label in ("[vdso]", "[vsyscall]")),
                         "executor_identity_mismatch")

    def _freeze(self):
        _require(self.seen == set(self.expected), "executor_identity_mismatch")
        self.threaded = True

    def _entry(self, tid, number, args):
        _require(number < 0x40000000, "executor_identity_mismatch")
        pending = (number, args, None)
        if number in (59, 109, 112, 322):
            raise _Failure("executor_identity_mismatch")
        if number == 9:
            address, length, prot, flags, fd, offset = args
            if self.threaded:
                _require(not prot & 4, "executor_identity_mismatch")
            if flags & 0x20:
                _require(not prot & 4, "executor_identity_mismatch")
            else:
                _require(fd < 2**31, "executor_identity_mismatch")
                image = self._image(tid, fd)
                _require(not (self.threaded and image[2] is not None),
                         "executor_identity_mismatch")
                if prot & 4:
                    _require(image[2] is not None, "executor_identity_mismatch")
                if self.threaded:
                    _require(not prot & 2, "executor_identity_mismatch")
                pending = (number, args, image)
        elif number in (10, 329):
            if args[2] & 4:
                _require(not self.threaded, "executor_identity_mismatch")
                self._range(tid, args[0], args[1], executable=True)
        elif number == 25:
            start, length = args[:2]
            for lo, hi, perms, _, _, _ in self._maps(tid):
                if lo < start + length and hi > start and "x" in perms:
                    raise _Failure("executor_identity_mismatch")
        elif number in (56, 57, 58, 435):
            if number == 56:
                flags = args[0]
            elif number == 435:
                _require(args[1] >= 8, "executor_identity_mismatch")
                mem = os.open(f"/proc/{tid}/mem", os.O_RDONLY | os.O_CLOEXEC)
                try:
                    flags_raw = os.pread(mem, 8, args[0])
                finally:
                    os.close(mem)
                _require(len(flags_raw) == 8, "executor_identity_mismatch")
                flags = struct.unpack("<Q", flags_raw)[0]
            else:
                flags = 0
            _require(not flags & (0x00800000 | 0x7E020000 | 0x00008000),
                     "executor_identity_mismatch")
            self._freeze()
        self.pending[tid] = pending

    def _exit(self, tid, result, failed):
        pending = self.pending.pop(tid, None)
        if pending is None:
            return
        number, args, image = pending
        if failed:
            return
        if number == 9 and image is not None:
            key, identity, name = image
            self._range(tid, result, args[1], key=key, offset=args[5])
            if name is not None:
                _require(_fingerprint(os.fstat(self.images[key][0])) == identity,
                         "executor_identity_mismatch")
                self.seen.add(name)
            self.mapping_events += 1
        if number in (9, 10, 25, 329):
            self._audit_executable_maps(tid)

    def _status(self, tid, status, usage):
        if os.WIFEXITED(status) or os.WIFSIGNALED(status):
            self.tids.discard(tid)
            self.pending.pop(tid, None)
            code = os.waitstatus_to_exitcode(status)
            if tid == self.leader:
                self.leader_exit, self.leader_usage = code, usage
            elif code:
                raise _Failure("native_execution_failed")
            return
        _require(os.WIFSTOPPED(status), "executor_identity_mismatch")
        sig, event = os.WSTOPSIG(status), status >> 16
        delivered = 0
        if not self.initial:
            _require(tid == self.leader and sig == signal.SIGTRAP and not event,
                     "executor_identity_mismatch")
            self._ptrace(0x4200, tid, 0, self._OPTIONS)
            _require(os.getpgid(tid) == self.leader, "executor_identity_mismatch")
            self._initial_maps(tid)
            self.initial = True
        elif event in (1, 2, 3):
            child = self.ctypes.c_ulong()
            self._ptrace(0x4201, tid, 0, self.ctypes.byref(child))
            duplicate = child.value in self.tids
            _require(child.value > 0, "executor_identity_mismatch")
            self.tids.add(child.value)
            self.owned_tids.add(child.value)
            self.new_tids.add(child.value)
            self.created_tracees += 1
            _require(not duplicate and len(self.tids) <= 256, "executor_identity_mismatch")
        elif event:
            raise _Failure("executor_identity_mismatch")
        elif sig == (signal.SIGTRAP | 0x80):
            info = self.ctypes.create_string_buffer(88)
            n = self._ptrace(0x420E, tid, 88, self.ctypes.byref(info))
            raw = info.raw
            op, arch = struct.unpack_from("<B3xI", raw)
            _require(arch == self._ARCH, "executor_identity_mismatch")
            if op == 1:
                _require(n >= 80, "executor_identity_mismatch")
                number, *args = struct.unpack_from("<7Q", raw, 24)
                self._entry(tid, number, tuple(args))
            elif op == 2:
                _require(n >= 33, "executor_identity_mismatch")
                result, failed = struct.unpack_from("<qB", raw, 24)
                self._exit(tid, result, failed)
            else:
                raise _Failure("executor_identity_mismatch")
        elif tid in self.new_tids and sig == signal.SIGSTOP:
            self.new_tids.remove(tid)
            _require(os.getpgid(tid) == self.leader, "executor_identity_mismatch")
            self._audit_executable_maps(tid)
        elif sig in (signal.SIGSTOP, signal.SIGTSTP, signal.SIGTTIN, signal.SIGTTOU):
            raise _Failure("executor_identity_mismatch")
        else:
            delivered = sig
        # An observed stop can cross the cutoff during image or child verification.
        # Account for its ownership first, then admit the ordinary resume.
        _require(time.monotonic() < self.deadline, "deadline_exceeded")
        self._ptrace(24, tid, 0, delivered)

    def start(self, pid):
        self.leader = pid
        self.tids.add(pid)
        self.owned_tids.add(pid)
        self.created_tracees = 1

    def _wait_discovered(self, tid, flags, time_left):
        # A group peek or /proc enumeration proposes a number. Before consuming
        # anything, bind a waitable object to the original, still-reserved PGID.
        pidfd = None
        options = flags | os.WEXITED | os.WSTOPPED
        try:
            status = Path(f"/proc/{tid}/status").read_text(encoding="ascii", errors="surrogateescape")
            fields = dict(row.split(":", 1) for row in status.splitlines() if ":" in row)
            if int(fields["Tgid"]) == tid:
                pidfd = os.pidfd_open(tid)
                kind, ident = os.P_PIDFD, pidfd
            else:
                # On Linux 6.8 a pidfd cannot address a nonleader thread.
                # Only our own tracer thread can supply its pending ptrace
                # status. Exclude waitable children of sibling host threads.
                if int(fields["TracerPid"]) != threading.get_native_id():
                    return 0, 0, None
                kind, ident = os.P_PID, tid
                options |= self._WNOTHREAD
            pending = os.waitid(kind, ident, options | os.WNOWAIT)
            if pending is None or pending.si_pid != tid or os.getpgid(tid) != self.leader:
                return 0, 0, None
            if time_left is not None:
                _require(time_left(), "native_execution_failed")
            result = os.waitid(kind, ident, options)
            if result is None:
                return 0, 0, None
            _require(result.si_pid == tid, "native_execution_failed")
        except (FileNotFoundError, ProcessLookupError, ChildProcessError):
            return 0, 0, None
        finally:
            if pidfd is not None:
                os.close(pidfd)
        if result.si_code in (os.CLD_TRAPPED, os.CLD_STOPPED):
            status = (result.si_status << 8) | 0x7f
        elif result.si_code == os.CLD_EXITED:
            status = result.si_status << 8
        else:
            _require(result.si_code in (os.CLD_KILLED, os.CLD_DUMPED), "native_execution_failed")
            status = result.si_status | (0x80 if result.si_code == os.CLD_DUMPED else 0)
        return tid, status, None

    def _collect_leader(self, flags):
        # Keep the result, including usage, before an ordinary terminal Ctrl-C
        # can unwind the caller. A direct exception from the wait leaves the
        # outcome ambiguous; only the launch-time pidfd may subsequently wait.
        previous = signal.getsignal(signal.SIGINT)
        defer = threading.current_thread() is threading.main_thread() and callable(previous)
        pending = None

        def defer_interrupt(signum, frame):
            nonlocal pending
            try:
                previous(signum, frame)
            except BaseException as error:
                if pending is None:
                    pending = error

        try:
            if defer:
                signal.signal(signal.SIGINT, defer_interrupt)
            if self.leader_wait_started:
                result = _wait_terminal_pidfd(self.leader_pin, self.leader, flags)
            else:
                self.leader_wait_started = True
                result = os.wait4(self.leader, flags)
            _require(result[0] == self.leader, "native_execution_failed")
            self.leader_wait_result = result
        finally:
            try:
                if defer:
                    signal.signal(signal.SIGINT, previous)
            finally:
                if pending is not None:
                    raise pending
        return result

    def _wait_owned(self, target, flags, *, retiring=False, time_left=None):
        """Keep the leader waitable until its private group has been retired."""
        if self.leader_wait_started or self.leader_exit is not None:
            if self.leader_exit is None:
                raise _Failure("native_execution_failed")
            if target < 0 or target == self.leader:
                raise ChildProcessError()
        if target < 0:
            # Peek before selecting a TID. A consuming group wait could release
            # the last reservation by returning the terminal leader itself.
            report = os.waitid(os.P_PGID, self.leader, flags | os.WSTOPPED | os.WEXITED | os.WNOWAIT)
            if report is None:
                return 0, 0, None
            target = report.si_pid
        if target != self.leader and target not in self.tids:
            return self._wait_discovered(target, flags, time_left)
        # Select only stops here. A trace stop may become a terminal exit
        # between a peek and a consuming wait4.
        report = os.waitid(os.P_PID, target, flags | os.WEXITED | os.WSTOPPED | os.WNOWAIT)
        if report is None:
            return 0, 0, None
        if report.si_code in (os.CLD_TRAPPED, os.CLD_STOPPED):
            if time_left is not None:
                _require(time_left(), "native_execution_failed")
            try:
                stop = os.waitid(os.P_PID, target, flags | os.WSTOPPED)
            except ChildProcessError:
                # A fatal signal can turn the pending stop into a zombie. The
                # next iteration must peek again with WEXITED enabled.
                return 0, 0, None
            if stop is None:
                return 0, 0, None
            return target, (stop.si_status << 8) | 0x7f, None
        _require(report.si_code in (os.CLD_EXITED, os.CLD_KILLED, os.CLD_DUMPED), "native_execution_failed")
        if time_left is not None:
            _require(time_left(), "native_execution_failed")
        if target != self.leader:
            # An exit peek still reserves this TID. Drop numeric signal authority
            # before consuming the exit. If interrupted first, the retained
            # group can rediscover the pending status and verify its ownership.
            self.tids.discard(target)
            return os.wait4(target, flags)
        # The terminal leader still reserves its session and group number.
        # Under SIGKILL no concurrent fork can outlive the post-signal census.
        members = set(_group_usage(target)[2])
        _require(target in members, "native_execution_failed")
        others = members - {target}
        if not others or retiring:
            if time_left is not None:
                _require(time_left(), "native_execution_failed")
            _signal_group(target, signal.SIGKILL)
            if time_left is not None:
                _require(time_left(), "native_execution_failed")
            members = set(_group_usage(target)[2])
            _require(target in members, "native_execution_failed")
            others = members - {target}
        if others:
            if not retiring and others.issubset(self.tids):
                terminal_codes = (os.CLD_EXITED, os.CLD_KILLED, os.CLD_DUMPED)
                for tid in others:
                    end = os.waitid(os.P_PID, tid, flags | os.WEXITED | os.WNOWAIT)
                    _require(end is not None and end.si_code in terminal_codes, "native_execution_failed")
                return 0, 0, None  # drain the already-terminal siblings before their leader
            _require(retiring, "native_execution_failed")
            # /proc lists thread-group leaders. A lost clone stop can leave
            # an unregistered TID waitable under one of those processes.
            for pid in others:
                try:
                    tasks = os.listdir(f"/proc/{pid}/task")
                except (FileNotFoundError, ProcessLookupError):
                    continue
                for name in tasks:
                    tid = int(name)
                    if tid not in self.tids:
                        observed = self._wait_discovered(tid, flags, time_left)
                        if observed[0]:
                            return observed
            return 0, 0, None
        if self.tids - {target}:
            return 0, 0, None
        if time_left is not None:
            _require(time_left(), "native_execution_failed")
        # A cancellation can land after the kernel consumed the status.
        # From this point no numeric operation may retry against this leader.
        return self._collect_leader(flags)

    def drain(self):
        events = 0
        while events < 256:
            progress = False
            for tid in tuple(self.tids):
                _require(time.monotonic() < self.deadline, "deadline_exceeded")
                waited, status, usage = self._wait_owned(tid, os.WNOHANG | self._WALL)
                if waited:
                    self._status(waited, status, usage)
                    progress = True
                    events += 1
            if not progress:
                break
        return events

    def finish(self):
        _require(self.initial and not self.tids and not self.new_tids
                 and self.leader_exit == 0 and self.seen == set(self.expected),
                 "executor_identity_mismatch")
        for fd, identity, name in self.images.values():
            observed, actual_name = self._hash_fd(fd)
            _require(observed == identity and actual_name == name, "executor_identity_mismatch")
        self.complete = True

    @staticmethod
    def _stop_tracee(tid, time_left, on_cancel):
        # A retry can only address this tracee before a wait consumes its exit.
        for _ in range(2):
            _require(time_left(), "native_execution_failed")
            try:
                os.kill(tid, signal.SIGKILL)
            except ProcessLookupError:
                return
            except (KeyboardInterrupt, SystemExit) as error:
                if on_cancel is None:
                    raise
                on_cancel(error)
            else:
                return

    def _retiring_event_child(self, tid, time_left, on_cancel):
        # The wait consumed the event. Read the same stopped tracee's message
        # before another wait or signal can invalidate it.
        for _ in range(2):
            _require(time_left(), "native_execution_failed")
            child = self.ctypes.c_ulong()
            try:
                self._ptrace(0x4201, tid, 0, self.ctypes.byref(child))
            except (KeyboardInterrupt, SystemExit) as error:
                if on_cancel is None:
                    raise
                on_cancel(error)
            except _Failure:
                # SIGKILL can invalidate the message. Group waits also discover children.
                break
            else:
                _require(child.value > 0, "native_execution_failed")
                return child.value
        return None

    def _cleanup_status(self, tid, status, usage, time_left, on_cancel):
        if tid not in self.owned_tids:
            self.owned_tids.add(tid)
            self.created_tracees += 1
        if os.WIFEXITED(status) or os.WIFSIGNALED(status):
            self.tids.discard(tid)
            if tid == self.leader:
                self.leader_exit = os.waitstatus_to_exitcode(status)
                self.leader_usage = usage
            return
        _require(os.WIFSTOPPED(status), "native_execution_failed")
        self.tids.add(tid)
        if status >> 16 in (1, 2, 3):
            child = self._retiring_event_child(tid, time_left, on_cancel)
            if child is not None:
                if child not in self.owned_tids:
                    self.owned_tids.add(child)
                    self.created_tracees += 1
                self.tids.add(child)
                self.new_tids.add(child)
                self._stop_tracee(child, time_left, on_cancel)
        self._stop_tracee(tid, time_left, on_cancel)

    def _reap_ready(self, end, *, time_left=None, on_cancel=None):
        # The bootstrap owns a fresh session/process group. Native setpgid/setsid
        # and untraced clones are refused. A scoped wait also finds children
        # whose creation events were lost when their parents received SIGKILL.
        if time_left is None:
            def time_left():
                return time.monotonic() < end
        progress = group_empty = False
        try:
            waited, status, usage = self._wait_owned(-self.leader, os.WNOHANG | self._WALL,
                                                     retiring=True, time_left=time_left)
        except ChildProcessError:
            group_empty = True
        else:
            if waited:
                self._cleanup_status(waited, status, usage, time_left, on_cancel)
                progress = True
        for tid in tuple(self.tids):
            if time.monotonic() >= end:
                break
            try:
                waited, status, usage = self._wait_owned(tid, os.WNOHANG | self._WALL,
                                                         retiring=True, time_left=time_left)
            except ChildProcessError:
                self.tids.discard(tid)
                continue
            if waited:
                self._cleanup_status(waited, status, usage, time_left, on_cancel)
                progress = True
        return group_empty and not self.tids, progress

    def kill_and_reap(self, cleanup_deadline=None, *, require_time_on_entry=False):
        self.retirement_verified = False
        if self.leader is None:
            return
        cancellation = None

        def remember(error):
            nonlocal cancellation
            if cancellation is None:
                cancellation = error

        def read_clock():
            # Retry an interrupted clock read once. Without a timestamp we
            # cannot admit another wait within the original budget.
            for _ in range(2):
                try:
                    return time.monotonic()
                except (KeyboardInterrupt, SystemExit) as error:
                    remember(error)
            return None

        def time_left():
            observed = read_clock()
            return observed is not None and observed < end

        def recover_leader():
            if not self.leader_wait_started:
                return
            outstanding = self.leader_wait_result is None
            if outstanding:
                _require(time_left(), "native_execution_failed")
                try:
                    self._collect_leader(os.WNOHANG | self._WALL)
                except (KeyboardInterrupt, SystemExit) as error:
                    remember(error)
            _require(self.leader_wait_result is not None, "native_execution_failed")
            self._cleanup_status(*self.leader_wait_result, time_left, remember)
            if outstanding:
                observed = read_clock()
                _require(observed is not None and observed <= end, "native_execution_failed")

        try:
            end = cleanup_deadline
            if end is None:
                start = read_clock()
                _require(start is not None, "native_execution_failed")
                end = start + 5
            _require(type(end) in (int, float) and math.isfinite(end), "native_execution_failed")
            recover_leader()
            allow_expired_wait = False
            if not require_time_on_entry and not self.tids and self.leader_exit is not None:
                # A known expired entry still admits one nonblocking group wait.
                entry = read_clock()
                _require(entry is not None, "native_execution_failed")
                allow_expired_wait = entry >= end
            for tid in tuple(self.tids):
                self._stop_tracee(tid, time_left, remember)
            while allow_expired_wait or time_left():
                try:
                    recover_leader()
                    empty, progress = self._reap_ready(end, time_left=time_left, on_cancel=remember)
                    if empty and allow_expired_wait:
                        # The recorded leader exit and this ECHILD complete the proof.
                        self.retirement_verified = True
                        break
                    if empty:
                        completed = read_clock()
                        self.retirement_verified = (self.leader_exit is not None
                                                    and completed is not None and completed <= end)
                        break
                    remaining = end - time.monotonic()
                    if remaining <= 0:
                        break
                    if not progress:
                        time.sleep(min(0.001, remaining))
                except (KeyboardInterrupt, SystemExit) as error:
                    remember(error)
                    if not time_left():
                        break
                allow_expired_wait = False
            _require(self.retirement_verified, "native_execution_failed")
        except (OSError, _Failure) as cleanup_error:
            if cancellation is None:
                raise
            cancellation.add_note("trace retirement not verified: " + type(cleanup_error).__name__)
            raise cancellation from cleanup_error
        if cancellation is not None:
            raise cancellation

    def receipt(self):
        return {"method": "ptrace-syscall-image-binding-v1",
                "status": "PASS" if self.complete else "FAIL",
                "profile_libraries_sha256": self.guard.profile_digest,
                "required_libraries": sorted(self.required),
                "observed_libraries": sorted(self.seen - {"executable"}),
                "executable_observed": "executable" in self.seen,
                "initial_loader_observed": self.initial,
                "mapping_events": self.mapping_events,
                "tracees_created": self.created_tracees,
                "tracee_ids": sorted(self.owned_tids),
                "remaining_tracees": len(self.tids),
                "threaded_closure_frozen": self.threaded,
                "complete": self.complete}

    def close(self):
        owned_fds = tuple(dict.fromkeys(fd for fd, _, _ in self.images.values()))
        self.images.clear()
        failure, notes = None, []
        for fd in owned_fds:
            try:
                os.close(fd)
            except BaseException as error:
                if failure is None or (isinstance(error, (KeyboardInterrupt, SystemExit))
                                       and not isinstance(failure, (KeyboardInterrupt, SystemExit))):
                    failure = error
                if len(notes) < 8:
                    notes.append("_RuntimeTrace.close: " + type(error).__name__[:64])
        if failure is not None:
            try:
                retained = getattr(failure, "__notes__", [])
                if type(retained) is list:
                    for note in notes[:max(0, 8 - len(retained))]:
                        failure.add_note(note)
            except BaseException:
                pass
            raise failure


@dataclass(eq=False)
class _NativeChild:
    pid: int
    stdout: object
    stderr: object
    exec_status: object
    child_ends: ExitStack
    parent_ends: ExitStack
    start_writer: int
    start_owner: ExitStack
    returncode: int | None = None
    signal_pin: int | None = None
    launch_error: BaseException | None = None
    ready_status: object | None = None
    bootstrap_ready: bool = False

    def await_exec(self, deadline):
        # Exec-status EOF can also mean the child died before creating its
        # session. Require the bootstrap's separate positive acknowledgement.
        with selectors.DefaultSelector() as selector:
            selector.register(self.exec_status, selectors.EVENT_READ)
            _require(selector.select(_remaining(deadline)), "deadline_exceeded")
            _remaining(deadline)
            _require(not os.read(self.exec_status.fileno(), 1), "native_execution_failed")
        self.exec_status.close()
        _require(self.ready_status is not None, "native_execution_failed")
        with selectors.DefaultSelector() as selector:
            selector.register(self.ready_status, selectors.EVENT_READ)
            _require(selector.select(_remaining(deadline)), "deadline_exceeded")
            _remaining(deadline)
            _require(os.read(self.ready_status.fileno(), 1) == b"R", "native_execution_failed")
        self.bootstrap_ready = True
        self.ready_status.close()

    def authorize_start(self, signal_pin, deadline):
        # A successful signal-zero probe on this child precedes the one-byte grant.
        _require(self.bootstrap_ready, "native_execution_failed")
        signal.pidfd_send_signal(signal_pin, 0)
        _remaining(deadline)
        _require(os.write(self.start_writer, b"1") == 1, "native_execution_failed")
        self.start_owner.close()


_NATIVE_SPAWN_LIBRARY = "libomnigenis_spawn.so.1.0.0"
_NATIVE_SPAWN_SHA256 = "dc06af5bb7255839dd68a7451c30554cb996b881249bd5382f3174890b71660f"
_NATIVE_SPAWN_SIZE = 15720


def _native_spawn_directory():
    import pwd
    return Path(pwd.getpwuid(os.geteuid()).pw_dir) / ".local/lib/omnigenis/native"


def _load_native_spawn(owned, deadline):
    import _ctypes
    import ctypes
    expected = {"sha256": _NATIVE_SPAWN_SHA256, "size_bytes": _NATIVE_SPAWN_SIZE}
    try:
        directory = _native_spawn_directory()
        _require(directory.is_absolute() and directory.resolve() == directory, "executor_unavailable")
        path = directory / _NATIVE_SPAWN_LIBRARY
        _require(path.is_file(), "executor_unavailable")
        fd, _ = _sealed_copy(path, expected, deadline)
        owned.callback(os.close, fd)
        _verify_bound_descriptor(fd, expected, deadline, "executor_identity_mismatch")
        lib = ctypes.CDLL(f"/proc/self/fd/{fd}", mode=os.RTLD_LOCAL | os.RTLD_NOW)
        owned.callback(_ctypes.dlclose, lib._handle)
        abi, spawn = lib.omnigenis_spawn_abi, lib.omnigenis_spawn_v1
        # dlopen may reuse an already-loaded pathname. Both entry points must
        # actually belong to executable mappings of this immutable inode.
        identity = os.fstat(fd)
        symbols = {ctypes.cast(symbol, ctypes.c_void_p).value for symbol in (abi, spawn)}
        bytes_left = 1048576
        with _open_read("/proc/self/maps", bytes_left, "executor_unavailable") as maps:
            while symbols:
                _require(time.monotonic() < deadline, "deadline_exceeded")
                limit = min(65536, bytes_left)
                row = maps.readline(limit + 1)
                if not row:
                    break
                _require(len(row) <= limit and row.endswith(b"\n"), "executor_unavailable")
                bytes_left -= len(row)
                address, perms, _, device, inode, *_ = row.split(maxsplit=5)
                major, minor = device.split(b":")
                if (b"x" in perms and int(inode) == identity.st_ino
                        and os.makedev(int(major, 16), int(minor, 16)) == identity.st_dev):
                    lo, hi = (int(end, 16) for end in address.split(b"-"))
                    symbols = {addr for addr in symbols if not lo <= addr < hi}
        _require(not symbols, "executor_identity_mismatch")
        abi.argtypes, abi.restype = [], ctypes.c_uint32
        _require(abi() == 1, "executor_identity_mismatch")
        strings, ints = ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_int)
        spawn.argtypes = (ctypes.c_char_p, strings, strings, ctypes.c_int, ctypes.c_int,
                          ctypes.c_int, ctypes.c_int, ints, ctypes.c_size_t, ints)
        spawn.restype = ctypes.c_int
        return spawn
    except _Failure:
        raise
    except (AttributeError, KeyError, OSError, ValueError) as error:
        raise _Failure("executor_unavailable") from error


def _launch_native(argv, *, cwd, env, pass_fds, birth_owner):
    import ctypes
    _require(type(birth_owner) is list and len(birth_owner) == 1
             and birth_owner[0] is None, "native_execution_failed")
    _require(sys.implementation.name == "cpython" and (3, 11) <= sys.version_info[:2] <= (3, 13),
             "executor_unavailable")
    deadline = float(env.get("OMNIGENIS_NATIVE_DEADLINE", "inf"))
    child_ends = ExitStack()
    owned = ExitStack()
    try:
        owned.callback(child_ends.close)
        spawn = _load_native_spawn(owned, deadline)
        stdin = child_ends.enter_context(open(os.devnull, "rb", buffering=0))

        def pipe():
            r, w = os.pipe()
            child_ends.callback(os.close, w)
            owned.callback(os.close, r)
            reader = owned.enter_context(io.FileIO(r, "rb", closefd=False))
            return reader, w

        stdout, out_w = pipe()
        stderr, err_w = pipe()
        status, status_w = pipe()
        if status_w < 3:
            status_w = fcntl.fcntl(status_w, fcntl.F_DUPFD_CLOEXEC, 3)
            child_ends.callback(os.close, status_w)
        start_owner = owned.enter_context(ExitStack())
        start_r, start_w = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
        child_ends.callback(os.close, start_r)
        start_owner.callback(os.close, start_w)
        ready, ready_w = pipe()
        child = _NativeChild(0, stdout, stderr, status, child_ends, owned, start_w, start_owner,
                             ready_status=ready)
        launch_env = {**env, "OMNIGENIS_NATIVE_START_FD": str(start_r),
                      "OMNIGENIS_NATIVE_READY_FD": str(ready_w)}
        arguments = tuple(os.fsencode(arg) for arg in argv)
        environment = tuple(os.fsencode(k) + b"=" + os.fsencode(v) for k, v in launch_env.items())
        _require(arguments and all(b"\0" not in item for item in (*arguments, *environment)),
                 "native_execution_failed")
        c_argv = (ctypes.c_char_p * (len(arguments) + 1))(*arguments)
        c_envp = (ctypes.c_char_p * (len(environment) + 1))(*environment)
        keep = tuple(sorted({*pass_fds, status_w, start_r, ready_w}))
        c_keep = (ctypes.c_int * len(keep))(*keep)
        result = (ctypes.c_int * 2)(-1, -1)

        def close_pidfd():
            if result[1] >= 0:
                os.close(result[1])

        owned.callback(close_pidfd)
        _remaining(deadline)
        # Publish the child and C result storage before birth. A Python signal
        # handler can raise after spawn or between return and the caller's
        # assignment; the supervisor already owns this retirement record.
        birth_owner[0] = (child, result)
        error = spawn(os.fsencode(cwd), c_argv, c_envp, stdin.fileno(), out_w, err_w,
                      status_w, c_keep, len(keep), result)
        if error:
            raise _Failure("executor_unavailable") from OSError(error, os.strerror(error))
        _require(result[0] > 0 and result[1] >= 0, "executor_unavailable")
        child.pid, child.signal_pin = result
        return child
    except BaseException as error:
        if birth_owner[0] is not None:
            # Publication transfers this stack and the original C result to
            # the command owner, including a no-birth failure. That owner
            # closes it once only after the outcome is proved.
            raise
        try:
            owned.close()
        except BaseException as cleanup_error:
            _finish_cleanup(error, [("launch_resources.close", cleanup_error)])
        raise


_NATIVE_CUSTODY_LOCK = threading.Lock()
_NATIVE_CUSTODY_SLOT = [None]


class _NativeCustody:
    """One pre-published owner; uncertainty prevents further native admission."""

    def __init__(self):
        self.owner_pid = os.getpid()
        self.birth_owner = [None]
        self.proc = self.trace = self.output = None
        self.active = True
        self.retirement_verified = False
        self.launch_close_attempted = self.trace_close_attempted = False
        self.launch_resources_closed = False
        self.trace_closed = True
        self.compatibility_handles_closed = False
        self.close_records = []

    def releasable(self):
        # Only in-memory completion flags are inspected here. In particular,
        # admission never waits, signals, probes, closes, or retries a child.
        return (not self.active and self.retirement_verified and self.launch_resources_closed
                and self.trace_closed
                and (self.output is None or
                     (self.output.done.is_set() and self.output.resources_closed
                      and (self.owner_pid != os.getpid() or not self.output.thread.is_alive()))))

    def finish(self, *, retirement_verified, proc, trace):
        failures = []
        self.proc, self.trace = proc, trace
        self.retirement_verified = bool(retirement_verified)
        record = self.birth_owner[0]
        child = None
        if record is None:
            if proc is None:
                # The launcher never published a native birth record.
                self.retirement_verified = self.launch_resources_closed = True
            else:
                # Compatibility objects used by existing private controls have
                # no native birth record. Never invent that record for them.
                self.launch_resources_closed = self.compatibility_handles_closed
        elif type(record) is tuple and len(record) == 2:
            child, result = record
            if not isinstance(child, _NativeChild):
                self.retirement_verified = False
                child = None
            elif tuple(result) == (-1, -1):
                # The published C storage still has the no-birth sentinel.
                self.retirement_verified = True
            elif not (result[0] > 0 and result[1] >= 0):
                self.retirement_verified = False
            elif (proc is not child or child.pid != result[0]
                  or child.signal_pin != result[1]):
                self.retirement_verified = False
        else:
            self.retirement_verified = False

        def close_once(close, stage):
            try:
                close()
            except BaseException as error:
                # Keep only closed diagnostic metadata, never a traceback that
                # may later contain the complete calling operation.
                self.close_records.append((stage, type(error).__name__,
                                           error.code if isinstance(error, _Failure)
                                           else "native_execution_failed"))
                failures.append((stage, error))
                return False
            return True

        if self.retirement_verified:
            if child is not None and not self.launch_close_attempted:
                self.launch_close_attempted = True
                self.launch_resources_closed = close_once(child.parent_ends.close,
                                                          "launch_pipe_close")
            if trace is not None and not self.trace_close_attempted:
                self.trace_close_attempted = True
                self.trace_closed = close_once(trace.close, "trace_close")
        elif trace is not None:
            self.trace_closed = False

        # Only this command publishes its terminal owner state. Reservation
        # and slot replacement remain serialized separately; contention there
        # cannot keep an otherwise completed owner permanently active.
        # releasable() still requires every retirement and closure proof.
        self.active = False
        return failures


def _reserve_native_custody(custody):
    # The caller already owns this object inside its cleanup scope. Defer the
    # supported main-thread SIGINT handler across nonblocking acquisition,
    # publication and release so an interrupt cannot strand the acquired lock.
    previous_handler = signal.getsignal(signal.SIGINT)
    defer = threading.current_thread() is threading.main_thread() and callable(previous_handler)
    acquired = False
    pending, initiating = None, None

    def defer_interrupt(signum, frame):
        nonlocal pending
        try:
            previous_handler(signum, frame)
        except BaseException as error:
            if pending is None or (isinstance(error, (KeyboardInterrupt, SystemExit))
                                   and not isinstance(pending, (KeyboardInterrupt, SystemExit))):
                pending = error

    try:
        if defer:
            signal.signal(signal.SIGINT, defer_interrupt)
        acquired = _NATIVE_CUSTODY_LOCK.acquire(blocking=False)
        _require(acquired, "resource_unavailable")
        previous = _NATIVE_CUSTODY_SLOT[0]
        if previous is not None and previous.releasable():
            _NATIVE_CUSTODY_SLOT[0] = None
        _require(_NATIVE_CUSTODY_SLOT[0] is None, "resource_unavailable")
        _NATIVE_CUSTODY_SLOT[0] = custody
    except BaseException as error:
        initiating = (pending if pending is not None
                      and (isinstance(pending, (KeyboardInterrupt, SystemExit))
                           or not isinstance(error, (KeyboardInterrupt, SystemExit))) else error)
        raise
    finally:
        failures = []
        if acquired:
            try:
                _NATIVE_CUSTODY_LOCK.release()
            except BaseException as error:
                failures.append(("custody_lock_release", error))
        if defer:
            try:
                signal.signal(signal.SIGINT, previous_handler)
            except BaseException as error:
                failures.append(("custody_signal_restore", error))
        target = (initiating if isinstance(initiating, (KeyboardInterrupt, SystemExit))
                  else pending if pending is not None else initiating)
        _finish_cleanup(target, failures)
        if target is not None:
            raise target


class _NativeWorkspaceProbe:
    """Independent read-only descriptors for one command's disk observations."""

    def __init__(self, view):
        self.source = None
        self.descriptors = []
        self.close_attempts = []
        self.capture_complete = False
        self.closed = False
        if view is not None:
            _require(type(view) is _IndexView and not view.retired and not view.closed,
                     "index_identity_mismatch")
            # Capture only values. The enclosing alignment may close/mutate its
            # view after refusal; the I/O owner never calls that object again.
            self.source = (
                view.directory, view.parent_fd, view.directory_fd,
                view.parent_identity, view.directory_identity,
                tuple((suffix, fd, tuple(expected["fingerprint"]))
                      for suffix, fd, expected in view.members),
                dict(view.link_identities),
            )
        self.members = ()
        self.parent_fd = self.directory_fd = None

    def capture(self):
        # Called synchronously before worker start, while the enclosing view
        # still owns the original numbers. Only duplication occurs here;
        # potentially blocking metadata observation belongs to the worker.
        if self.source is None:
            self.capture_complete = True
            return
        (self.directory, parent, directory, self.parent_identity,
         self.directory_identity, members, self.link_identities) = self.source

        def duplicate(fd):
            owned = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)
            self.descriptors.append(owned)
            return owned

        self.parent_fd = duplicate(parent)
        self.directory_fd = duplicate(directory)
        copied = []
        for suffix, original, expected in members:
            owned = duplicate(original)
            # The symlink still names the original descriptor. Observe its text
            # without dereferencing it; fstat uses this owner's verified copy.
            copied.append((suffix, f"/proc/self/fd/{original}", owned, expected))
        self.members = tuple(copied)
        self.capture_complete = True

    def verify_capture(self):
        _require(self.capture_complete, "index_identity_mismatch")
        if self.source is None:
            return
        for fd, expected in ((self.parent_fd, self.parent_identity),
                             (self.directory_fd, self.directory_identity)):
            observed = os.fstat(fd)
            _require(stat.S_ISDIR(observed.st_mode)
                     and _fingerprint(observed)[:len(expected)] == expected,
                     "index_identity_mismatch")
        for _, _, fd, expected in self.members:
            observed = os.fstat(fd)
            _require(stat.S_ISREG(observed.st_mode)
                     and _fingerprint(observed) == expected
                     and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY,
                     "index_identity_mismatch")

    def allowed_links(self, root):
        if self.source is None:
            return {}
        code = "index_identity_mismatch"
        _require(not self.closed and self.directory.parent == Path(root)
                 and self.directory.resolve() == self.directory, code)
        _require(_fingerprint(os.fstat(self.parent_fd))[:2] == self.parent_identity
                 == _fingerprint(Path(root).lstat())[:2], code)
        _require(_fingerprint(os.fstat(self.directory_fd)) == self.directory_identity
                 == _fingerprint(os.stat(self.directory.name, dir_fd=self.parent_fd,
                                        follow_symlinks=False)), code)
        names = {"index" + suffix for suffix in INDEX_SUFFIXES}
        _require(tuple(row[0] for row in self.members) == INDEX_SUFFIXES
                 and set(self.link_identities) == names
                 and set(os.listdir(self.directory_fd)) == names, code)
        links = {}
        for suffix, target, owned, expected in self.members:
            name = "index" + suffix
            observed = os.stat(name, dir_fd=self.directory_fd, follow_symlinks=False)
            _require(stat.S_ISLNK(observed.st_mode)
                     and _fingerprint(observed) == self.link_identities[name]
                     and os.readlink(name, dir_fd=self.directory_fd) == target
                     and _fingerprint(os.fstat(owned)) == expected
                     and fcntl.fcntl(owned, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY,
                     code)
            links[self.directory / name] = (target, owned, expected, self.link_identities[name])
        return links

    def close(self):
        failures = []
        _require(not self.close_attempts, "native_execution_failed")
        for fd in self.descriptors:
            attempt = {"fd": fd, "returned": False}
            self.close_attempts.append(attempt)
            try:
                os.close(fd)
            except BaseException as error:
                # Never retry a numeric close: the original descriptor may
                # already have been released even when close reports an error.
                failures.append(("output_index_close", error))
            else:
                attempt["returned"] = True
        self.closed = not failures
        if self.closed:
            self.descriptors.clear()
        return failures


class _NativeOutputStopped(Exception):
    """Internal cancellation of optional output; never an acceptance result."""


class _NativeOutputOwner:
    """One exclusive file writer with a finite queue and explicit completion."""

    def __init__(self, cwd, stdout_path, stderr_path, limits, deadline, index_view):
        import queue
        self.queue = queue.Queue(maxsize=2)
        self.cwd, self.paths = cwd, (stdout_path, stderr_path)
        self.limits, self.deadline = limits, deadline
        self.probe = _NativeWorkspaceProbe(index_view)
        self.streams = {}
        self.stream_close_attempts = []
        self.ready, self.done = threading.Event(), threading.Event()
        self._stop, self._finish = threading.Event(), threading.Event()
        self._state_lock = threading.Lock()
        self._disk_requested = self._disk_completed = 0
        self.counts = {"stdout_bytes": 0, "stderr_bytes": 0}
        self._failure_record, self._close_records = None, ()
        self._pending_error, self._close_pending = None, ()
        self.success = self.resources_closed = False
        self._start_attempted = False
        # Daemon designation is not the custody mechanism. The pre-reserved
        # module slot owns this object until explicit completion and closure.
        # A stalled worker consumes that one slot; another one is not started.
        self.thread = threading.Thread(target=self._work, name="omnigenis-output", daemon=True)

    def prepare(self):
        # Protect duplication plus publication against the existing supported
        # main-thread SIGINT handoff. No child or I/O thread exists yet.
        previous = signal.getsignal(signal.SIGINT)
        defer = threading.current_thread() is threading.main_thread() and callable(previous)
        pending, initiating = None, None

        def defer_interrupt(signum, frame):
            nonlocal pending
            try:
                previous(signum, frame)
            except BaseException as error:
                if pending is None:
                    pending = error

        try:
            if defer:
                signal.signal(signal.SIGINT, defer_interrupt)
            self.probe.capture()
        except BaseException as error:
            initiating = (pending if pending is not None
                          and (isinstance(pending, (KeyboardInterrupt, SystemExit))
                               or not isinstance(error, (KeyboardInterrupt, SystemExit))) else error)
            raise
        finally:
            restore_failure = None
            if defer:
                try:
                    signal.signal(signal.SIGINT, previous)
                except BaseException as error:
                    restore_failure = error
            target = (initiating if isinstance(initiating, (KeyboardInterrupt, SystemExit))
                      else pending if pending is not None else initiating)
            _finish_cleanup(target, [("output_capture_restore", restore_failure)]
                            if restore_failure is not None else [])
            if target is not None:
                raise target

    def start(self):
        _require(not self._start_attempted and not self.done.is_set()
                 and self.probe.capture_complete, "native_execution_failed")
        # Publish before entering Thread.start(): it may create a thread and
        # then raise before returning. No exception or not-alive observation
        # is treated as proof that a writer was never created.
        self._start_attempted = True
        self.thread.start()

    def _close_unstarted(self):
        _require(not self._start_attempted and not self.streams
                 and not self.ready.is_set(), "native_execution_failed")
        if self.done.is_set():
            return
        # No writer-start boundary was entered, so this command still owns
        # the partially captured descriptors exclusively. close() records each
        # attempted number once; a failed/ambiguous close keeps custody.
        failures = self.probe.close()
        # A capture exception can occur after duplication but before its
        # number is recorded. Closing the known list does not prove that all
        # acquired descriptors were accounted for; incomplete capture remains
        # quarantined even when every recorded close returned successfully.
        self.resources_closed = self.probe.closed and self.probe.capture_complete
        selected = None
        for _, error in failures:
            if selected is None or (isinstance(error, (KeyboardInterrupt, SystemExit))
                                     and not isinstance(selected, (KeyboardInterrupt, SystemExit))):
                selected = error
        with self._state_lock:
            self._failure_record = self._record(selected) if selected is not None else None
            self._pending_error = selected
            self._close_records = tuple((stage, self._record(error), id(error))
                                        for stage, error in failures)
            self._close_pending = tuple(failures)
        # This is failed-start completion, never successful output. A partial
        # close cannot satisfy the resources_closed admission predicate.
        self.done.set()

    def stop(self):
        self._stop.set()
        if not self._start_attempted:
            self._close_unstarted()

    def request_finish(self):
        self._finish.set()

    def request_disk(self):
        with self._state_lock:
            if self._disk_requested == self._disk_completed:
                self._disk_requested += 1

    @staticmethod
    def _record(error):
        # A retained owner must not retain an exception traceback after the
        # monitor raises it, which would keep the whole calling operation.
        if isinstance(error, KeyboardInterrupt):
            return ("KeyboardInterrupt", tuple(error.args))
        if isinstance(error, SystemExit):
            return ("SystemExit", error.code)
        return ("_Failure", error.code if isinstance(error, _Failure)
                else "native_execution_failed")

    @staticmethod
    def _error(record):
        if record is None:
            return None
        kind, value = record
        if kind == "KeyboardInterrupt":
            return KeyboardInterrupt(*value)
        if kind == "SystemExit":
            return SystemExit(value)
        return _Failure(value)

    @property
    def close_failures(self):
        with self._state_lock:
            originals = {id(error): error for _, error in self._close_pending}
            self._close_pending = ()
            return tuple((stage, originals[identity] if identity in originals else self._error(record))
                         for stage, record, identity in self._close_records)

    def poll(self):
        with self._state_lock:
            # Transfer an initiating exception once, before the monitor raises
            # it. Retained metadata never holds its later caller traceback.
            error, self._pending_error = self._pending_error, None
            if error is not None:
                self._close_pending = tuple((stage, item) for stage, item in self._close_pending
                                            if item is not error)
            else:
                error = self._error(self._failure_record)
            return (error, dict(self.counts),
                    self._disk_requested != self._disk_completed)

    def can_accept(self):
        with self._state_lock:
            disk_pending = self._disk_requested != self._disk_completed
        return not disk_pending and not self.queue.full() and not self.done.is_set()

    def submit(self, name, value):
        import queue
        _require(name in self.counts and type(value) is bytes and 0 < len(value) <= 65536
                 and not self._finish.is_set() and not self._stop.is_set(),
                 "native_execution_failed")
        try:
            self.queue.put_nowait((name, value))
        except queue.Full:
            # The sole producer checks capacity before reading a pipe. Refuse
            # rather than block the monitor if that invariant is violated.
            raise _Failure("native_execution_failed") from None

    def _checkpoint(self):
        if self._stop.is_set():
            raise _NativeOutputStopped()
        _remaining(self.deadline)

    def _check_disk(self):
        self._checkpoint()
        _require(_owned_size(self.cwd, index_view=self.probe) <= self.limits.disk_bytes,
                 "resource_limit_exceeded")
        self._checkpoint()
        _require(shutil.disk_usage(self.cwd).free >= self.limits.free_disk_bytes,
                 "resource_limit_exceeded")
        self._checkpoint()

    def _work(self):
        import queue
        streams, failure, failures, completed = self.streams, None, [], False
        try:
            self._checkpoint()
            self.probe.verify_capture()
            for name, path in zip(("stdout_bytes", "stderr_bytes"), self.paths):
                self._checkpoint()
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                self._checkpoint()
                streams[name] = path.open("xb", buffering=0)
                self._checkpoint()
                os.chmod(path, 0o600)
            self._check_disk()
            self.ready.set()
            while True:
                self._checkpoint()
                try:
                    name, value = self.queue.get(timeout=0.01)
                except queue.Empty:
                    with self._state_lock:
                        requested = self._disk_requested
                        disk_pending = requested != self._disk_completed
                    if disk_pending:
                        self._check_disk()
                        with self._state_lock:
                            self._disk_completed = requested
                    # The producer may have filled the queue after get()
                    # reported Empty and then published its finish request.
                    # Once finish is visible, no further submissions occur.
                    if self._finish.is_set() and self.queue.empty():
                        break
                    continue
                stream, sent = streams[name], 0
                view = memoryview(value)
                while sent < len(view):
                    self._checkpoint()
                    count = stream.write(view[sent:])
                    _require(type(count) is int and 0 < count <= len(view) - sent,
                             "native_execution_failed")
                    sent += count
                    with self._state_lock:
                        self.counts[name] += count
                self._checkpoint()
                stream.flush()
                del view, value
            # A finish request is issued only after exact process retirement.
            # Completion still requires every admitted byte, both fsyncs and
            # the final workspace observation under the original cutoff.
            for stream in streams.values():
                self._checkpoint()
                stream.flush()
            for stream in streams.values():
                self._checkpoint()
                os.fsync(stream.fileno())
            self._check_disk()
            completed = True
        except _NativeOutputStopped:
            pass
        except BaseException as error:
            failure = self._record(error)
            # Report the failure before close(), which can itself stall. The
            # monitor must be able to retire the child independently of it.
            with self._state_lock:
                self._failure_record = failure
                self._pending_error = error
        finally:
            # These unbuffered streams are closed by their sole owner. The
            # monitor never closes them concurrently or joins this thread
            # before exact child retirement and positive I/O completion.
            for name, stream in streams.items():
                attempt = {"name": name, "stream": stream, "returned": False}
                self.stream_close_attempts.append(attempt)
                try:
                    stream.close()
                except BaseException as error:
                    failures.append(("output_" + name + "_close", error))
                else:
                    attempt["returned"] = True
            failures.extend(self.probe.close())
            self.resources_closed = not failures
            selected = None
            for _, error in failures:
                if failure is None or (isinstance(error, (KeyboardInterrupt, SystemExit))
                                       and failure[0] not in ("KeyboardInterrupt", "SystemExit")):
                    failure, selected = self._record(error), error
            if completed and failure is None:
                try:
                    self._checkpoint()
                except _NativeOutputStopped:
                    completed = False
                except BaseException as error:
                    failure, selected = self._record(error), error
            with self._state_lock:
                self._failure_record = failure
                if selected is not None:
                    self._pending_error = selected
                self._close_records = tuple((stage, self._record(error), id(error))
                                            for stage, error in failures)
                self._close_pending = tuple(failures)
                self.success = completed and failure is None and self.resources_closed
            self.done.set()


def _run_native(argv: list[str], *, cwd: Path, deadline: float, limits: _CommandLimits,
                stdout_path: Path, stderr_path: Path, pass_fds: tuple[int, ...] = (),
                index_view=None, runtime_guard=None, execution_role="LOCAL_CONTROL",
                discovery_tool=None, sort_input=None, cpu=None) -> dict:
    """Supervise one owned process group; any failed bound is a refusal."""
    _remaining(deadline)
    _require(type(argv) is list and argv and all(type(x) is str and "\0" not in x for x in argv),
             "native_execution_failed")
    _require(type(limits) is _CommandLimits and all(type(getattr(limits, name)) is int
             and getattr(limits, name) > 0 for name in
             ("address_space_bytes", "rss_bytes", "wall_seconds", "stdout_bytes", "stderr_bytes", "file_bytes", "disk_bytes"))
             and type(limits.free_disk_bytes) is int and limits.free_disk_bytes >= 0, "resource_unavailable")
    cwd, stdout_path, stderr_path = Path(cwd), Path(stdout_path), Path(stderr_path)
    _require(cwd.is_absolute() and cwd.resolve() == cwd and cwd.is_dir()
             and cwd in stdout_path.parents and cwd in stderr_path.parents
             and stdout_path != stderr_path, "resource_unavailable")
    _require(execution_role in ("LOCAL_CONTROL", "DISCOVERY_ONLY", "SCIENTIFIC_EXECUTOR"),
             "executor_identity_mismatch")
    try:
        admitted_cpus = os.sched_getaffinity(0)
    except OSError:
        raise _Failure("executor_unavailable") from None
    if cpu is None:
        _require(execution_role == "LOCAL_CONTROL" and bool(admitted_cpus), "executor_unavailable")
        cpu = min(admitted_cpus)
    _require(type(cpu) is int and cpu >= 0 and cpu in admitted_cpus, "executor_unavailable")
    wall = min(float(limits.wall_seconds), _remaining(deadline))
    cpu_limit = max(1, math.ceil(wall))
    environment = {"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C", "TZ": "UTC",
                   "TMPDIR": str(cwd), "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
                   "MKL_NUM_THREADS": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"}
    receipt = {"argv": argv, "cwd": str(cwd), "status": "FAIL", "exit_code": None,
               "cpu_affinity": [cpu], "peak_sampled_group_rss_bytes": 0,
               "final_maxrss_bytes": None, "wall_seconds": None,
               "stdout_bytes": 0, "stderr_bytes": 0,
               "pass_fds": list(pass_fds),
               "bootstrap": {"interpreter": sys.executable, "version": platform.python_version(),
                             "flags": ["-I", "-S", "-B"], "code_sha256": _sha(_NATIVE_BOOTSTRAP.encode("ascii"))}}
    _require(execution_role != "SCIENTIFIC_EXECUTOR" or type(runtime_guard) is _RuntimeGuard,
             "executor_identity_mismatch")
    _require((execution_role == "DISCOVERY_ONLY") == (discovery_tool is not None),
             "executor_identity_mismatch")
    if discovery_tool is not None:
        _require(type(discovery_tool) is tuple and len(discovery_tool) == 2
                 and runtime_guard is None, "executor_identity_mismatch")
        discovery_fd, expected = discovery_tool
        _require(type(discovery_fd) is int and discovery_fd >= 0 and len(argv) == 2
                 and argv[0] == f"/proc/self/fd/{discovery_fd}"
                 and type(pass_fds) is tuple and len(pass_fds) == 2
                 and pass_fds[0] == discovery_fd and type(pass_fds[1]) is int
                 and pass_fds[1] != discovery_fd
                 and argv[1] == f"/proc/self/fd/{pass_fds[1]}", "executor_identity_mismatch")
        required_seals = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
        try:
            seals = fcntl.fcntl(discovery_fd, fcntl.F_GET_SEALS)
        except OSError:
            raise _Failure("executor_identity_mismatch") from None
        _require(seals & required_seals == required_seals, "executor_identity_mismatch")
        bound = _verify_bound_descriptor(discovery_fd, expected, deadline, "executor_identity_mismatch")
        receipt["discovery_binding"] = {
            "method": "sealed-script-descriptor-v1", "status": "PASS",
            "source_path": "/usr/bin/ldd", "fd": discovery_fd, **bound,
            "seals": seals, "required_seals": required_seals,
        }
    if execution_role == "SCIENTIFIC_EXECUTOR" and len(argv) > 1 and argv[1] == "sort":
        _require(sort_input is not None, "promotion_failed")
    if sort_input is not None:
        _require(type(sort_input) is tuple and len(sort_input) == 3
                 and execution_role == "SCIENTIFIC_EXECUTOR"
                 and type(runtime_guard) is _RuntimeGuard and len(argv) > 1
                 and argv[1] == "sort", "promotion_failed")
        canonical_fd, canonical_expected, native_expected = sort_input
        _require(type(canonical_fd) is int and canonical_fd >= 0
                 and canonical_fd in pass_fds
                 and canonical_fd not in (runtime_guard.executable_fd, runtime_guard.loader_fd)
                 and argv[-1] == f"/proc/self/fd/{canonical_fd}", "promotion_failed")
        try:
            _require(fcntl.fcntl(canonical_fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY,
                     "promotion_failed")
        except OSError:
            raise _Failure("promotion_failed") from None
        bound = _verify_bound_descriptor(canonical_fd, canonical_expected, deadline, "promotion_failed")
        receipt["input_binding"] = {
            "method": "canonical-sam-descriptor-v1", "status": "PASS",
            "source_name": "canonical.sam", "fd": canonical_fd, **bound,
            "normalization_source": {"source_name": "native.sam", **native_expected},
        }
    execution_argv = argv
    if runtime_guard is not None:
        _require(type(runtime_guard) is _RuntimeGuard
                 and argv[0] == f"/proc/self/fd/{runtime_guard.executable_fd}",
                 "executor_identity_mismatch")
        seals = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
        for fd in (runtime_guard.loader_fd, runtime_guard.executable_fd):
            _require(fcntl.fcntl(fd, fcntl.F_GET_SEALS) & seals == seals,
                     "executor_identity_mismatch")
        execution_argv = [f"/proc/self/fd/{runtime_guard.loader_fd}", "--argv0", argv[0],
                          argv[0], *argv[1:]]
        pass_fds = tuple(sorted(set((*pass_fds, runtime_guard.loader_fd, runtime_guard.executable_fd))))
    receipt["execution_role"] = execution_role
    receipt["pass_fds"] = list(pass_fds)
    receipt["runtime_binding"] = (
        {"status": "FAIL", "complete": False, "role": execution_role}
        if runtime_guard is not None else {"status": "NOT_APPLICABLE", "role": execution_role})
    started = time.monotonic()
    effective_deadline = min(deadline, started + wall)
    environment["OMNIGENIS_NATIVE_DEADLINE"] = repr(effective_deadline)
    proc, usage, code, trace = None, None, None, None
    # Queue payloads are bounded by five simultaneous 64-KiB values
    # (two queued, one writer, one read and one possible clipped copy).
    # Reserve additional owner/queue bookkeeping without claiming an
    # allocator, thread-stack or physical-RSS measurement.
    _array_budget(1048576, effective_deadline)
    # Construction acquires no native resources and does not publish the slot.
    # Keep this exact owner available before entering reservation's handoff.
    custody = _NativeCustody()
    birth_owner = custody.birth_owner
    output = None
    accepted_output = {"stdout_bytes": 0, "stderr_bytes": 0}
    retirement_confirmed = False
    trace_registered = False
    initiating_error = None
    reaped, killed_at, last_disk = False, None, started
    leader_may_be_reaped = False
    leader_pin = None
    group_pin = False
    retained_terminal = False
    retained_group_killed = False
    retained_sample = None
    final_group_sample = None
    original_leader_gone = False
    retired_before_session = False
    last_usage, members = started - 0.025, []
    cleanup_errors, trace_reaping_verified = [], False
    omitted_errors = 0
    retirement_cancellation = None
    cleanup_deadline = None
    remaining_group_member_ids, group_exit_verified = None, False
    output_body_failure = None

    def signal_owned_group(signum):
        nonlocal retained_group_killed, retired_before_session
        if (not reaped and not leader_may_be_reaped
                and (trace is None or (trace.leader_exit is None and
                                       getattr(trace, "leader_wait_started", False) is not True))):
            if isinstance(proc, _NativeChild) and not proc.bootstrap_ready and signum == signal.SIGKILL:
                # Before bootstrap readiness the start grant has never been
                # issued. Only this direct child can exist, even across setsid.
                # Its birth pidfd is independent of all process-number reuse.
                retired_before_session = True
                try:
                    signal.pidfd_send_signal(proc.signal_pin, signal.SIGKILL)
                except ProcessLookupError:
                    pass  # Confirm the original child with a descriptor wait.
                retained_group_killed = True
                return
            # The unconsumed session leader still reserves this numeric group ID.
            _signal_group(proc.pid, signum)
            if signum == signal.SIGKILL and trace is None:
                retained_group_killed = True

    def note_cleanup_failure(stage, error):
        nonlocal retirement_cancellation, omitted_errors
        if retirement_cancellation is None and isinstance(error, (KeyboardInterrupt, SystemExit)):
            retirement_cancellation = error
        if len(cleanup_errors) >= _MAX_CLEANUP_ERRORS:
            omitted_errors += 1
            return
        cleanup_errors.append({
            "stage": stage, "exception_type": type(error).__name__,
            "diagnostic": error.code if isinstance(error, _Failure) else "native_execution_failed",
            "errno": error.errno if isinstance(error, OSError) else None,
        })

    def cleanup_time(*, retry_before=None):
        # One retry can recover a timestamp without replacing the first
        # cancellation. Retrying an admission requires time still available.
        for attempt in range(2):
            try:
                observed = time.monotonic()
            except (KeyboardInterrupt, SystemExit) as clock_error:
                note_cleanup_failure("cleanup_clock", clock_error)
            else:
                if attempt and retry_before is not None and observed >= retry_before:
                    return None
                return observed
        return None

    def record_output_close(stage, error, body):
        nonlocal output_body_failure
        if output_body_failure is None and isinstance(body, _Failure):
            output_body_failure = body
        note_cleanup_failure(stage, error)

    def group_sample():
        nonlocal retained_sample
        if retired_before_session:
            return 0, 0.0, [] if reaped else [proc.pid]
        if trace is not None and getattr(trace, "leader_wait_started", False) is True:
            _require(trace.leader_exit is not None, "native_execution_failed")
            return 0, 0.0, []
        if trace is None and final_group_sample is not None:
            # Only the terminal leader remained at the final consuming wait.
            # The group number may already have been released.
            if reaped or original_leader_gone:
                return final_group_sample
            return final_group_sample[0], final_group_sample[1], None
        if retained_sample is not None:
            sample, retained_sample = retained_sample, None
            return sample
        if trace is None:
            _require(not leader_may_be_reaped, "native_execution_failed")
        return _group_usage(proc.pid)

    def wait_untraced(*, cleanup=False):
        nonlocal leader_may_be_reaped, retained_terminal, retained_sample, final_group_sample, original_leader_gone
        pending_wait = (0, 0, None)
        if reaped:
            return pending_wait

        def within_cutoff():
            if cleanup_deadline is None:
                return True
            now = cleanup_time(retry_before=cleanup_deadline)
            return now is not None and now <= cleanup_deadline

        def consume_leader(sample=None):
            nonlocal reaped, usage, leader_may_be_reaped, final_group_sample, retained_sample
            previous = signal.getsignal(signal.SIGINT)
            defer = threading.current_thread() is threading.main_thread() and callable(previous)
            pending = None

            def defer_interrupt(signum, frame):
                nonlocal pending
                try:
                    previous(signum, frame)
                except BaseException as error:
                    if pending is None:
                        pending = error

            try:
                if defer:
                    signal.signal(signal.SIGINT, defer_interrupt)
                if not within_cutoff():
                    return pending_wait
                if sample is None:
                    result = _wait_terminal_pidfd(leader_pin, proc.pid, os.WNOHANG)
                else:
                    # A failure of wait4 itself can still leave consumption ambiguous.
                    retained_sample = None
                    final_group_sample = sample
                    leader_may_be_reaped = True
                    if retired_before_session:
                        result = _wait_terminal_pidfd(leader_pin, proc.pid, os.WNOHANG)
                    else:
                        result = os.wait4(proc.pid, os.WNOHANG)
                    if not result[0]:
                        final_group_sample = None
                        leader_may_be_reaped = False
                if result[0]:
                    # Keep the consumed status and usage before restoring the caller's handler.
                    _, status, usage = result
                    proc.returncode = os.waitstatus_to_exitcode(status)
                    receipt["exit_code"] = proc.returncode
                    reaped = True
                return result
            finally:
                if defer:
                    try:
                        signal.signal(signal.SIGINT, previous)
                    finally:
                        if pending is not None:
                            raise pending

        options = os.WEXITED | os.WNOHANG | os.WNOWAIT
        if leader_may_be_reaped:
            # A signal may have interrupted the final wait before or after it
            # consumed the status. Wait on the original descriptor so another
            # reaper cannot replace the child between proof and consumption.
            _require(final_group_sample is not None and leader_pin is not None, "native_execution_failed")
            try:
                return consume_leader()
            except ChildProcessError:
                original_leader_gone = True
                raise

        retained_sample = None
        if not retained_terminal:
            try:
                if retired_before_session:
                    status = os.waitid(os.P_PIDFD, leader_pin, options)
                else:
                    status = os.waitid(os.P_PID, proc.pid, options)
            except ChildProcessError:
                leader_may_be_reaped = True
                raise
            if status is None:
                return pending_wait
            retained_terminal = True

        # The terminal, unconsumed leader reserves its group's numeric ID on
        # kernels both with and without group-scoped pidfds.
        def retained_census():
            nonlocal leader_may_be_reaped
            if retired_before_session:
                return 0, 0.0, [proc.pid]  # Direct terminal child retained by WNOWAIT.
            sample = _group_usage(proc.pid)
            if proc.pid not in sample[2]:
                # A terminal waitable leader remains visible even as its peers
                # exit. Losing that witness invalidates every numeric operation.
                leader_may_be_reaped = True
                raise _Failure("native_execution_failed")
            return sample

        retained_sample = retained_census()
        if not retained_group_killed and retained_sample[2] == [proc.pid]:
            # A fork can change the group during /proc enumeration. SIGKILL to
            # the reserved group also covers concurrent forks on Linux. The
            # terminal leader's status is fixed; only the subsequent census
            # can authorize the final wait.
            if not within_cutoff():
                return pending_wait
            retained_sample = None
            signal_owned_group(signal.SIGKILL)
            if not within_cutoff():
                return pending_wait
            retained_sample = retained_census()
        rss, cpu_used, observed = retained_sample
        siblings = [pid for pid in observed if pid != proc.pid]
        if siblings:
            if killed_at is not None or cleanup:
                for sibling in siblings:
                    if not within_cutoff():
                        break
                    try:
                        # Only an adopted terminal child can be consumed. Check
                        # its group *after* observing the waitable child so a
                        # stale sample cannot admit an unrelated child.
                        status = os.waitid(os.P_PID, sibling, options)
                        if status is None or os.getpgid(sibling) != proc.pid:
                            continue
                        if not within_cutoff():
                            break
                        retained_sample = None
                        result = os.wait4(sibling, os.WNOHANG)
                    except (ChildProcessError, ProcessLookupError):
                        continue
                    return result if cleanup else pending_wait
            return pending_wait
        return consume_leader((rss, cpu_used, []))

    bootstrap_argv = [sys.executable, "-I", "-S", "-B", "-c", _NATIVE_BOOTSTRAP,
                      str(cpu), str(limits.address_space_bytes), str(cpu_limit), str(limits.file_bytes),
                      "trace" if runtime_guard is not None else "plain", *execution_argv]

    try:
        _reserve_native_custody(custody)
        if runtime_guard is not None:
            trace = _RuntimeTrace(runtime_guard, effective_deadline)
            custody.trace = trace
            custody.trace_closed = False
        output = _NativeOutputOwner(cwd, stdout_path, stderr_path, limits,
                                    effective_deadline, index_view)
        # Custody is published before starting a thread or creating a child.
        custody.output = output
        output.prepare()
        output.start()
        while not output.ready.wait(min(0.01, _remaining(effective_deadline))):
            output_error, _, _ = output.poll()
            if output_error is not None:
                raise output_error
            _require(not output.done.is_set(), "native_execution_failed")
        _remaining(effective_deadline)
        with _owned_context(selectors.DefaultSelector(), "output_selector", record_output_close) as selector:
            try:
                _require(cpu in os.sched_getaffinity(0), "executor_unavailable")
            except OSError:
                raise _Failure("executor_unavailable") from None
            _remaining(effective_deadline)
            # Popen can already own a child while reading its exec-status pipe.
            # Keep exceptions from the main thread's SIGINT handler pending until
            # this frame owns the result. The child's signal mask stays unchanged.
            previous = signal.getsignal(signal.SIGINT)
            defer = threading.current_thread() is threading.main_thread() and callable(previous)
            pending = None
            handoff = "native_launch"

            def defer_interrupt(signum, frame):
                nonlocal pending
                try:
                    previous(signum, frame)
                except BaseException as interrupt:
                    if pending is None:
                        pending = interrupt
                    else:
                        note_cleanup_failure(handoff + "_handoff", interrupt)

            try:
                if defer:
                    signal.signal(signal.SIGINT, defer_interrupt)
                proc = _launch_native(bootstrap_argv, cwd=cwd, env=environment,
                                      pass_fds=pass_fds, birth_owner=birth_owner)
                if isinstance(proc, _NativeChild):
                    leader_pin = proc.signal_pin
                    proc.child_ends.close()
                    if proc.launch_error is not None:
                        raise proc.launch_error
                if trace is not None:
                    handoff = "trace_registration"
                    trace.start(proc.pid)
                    trace_registered = True
                    try:
                        if leader_pin is None:
                            leader_pin = os.pidfd_open(proc.pid)
                        trace.leader_pin = leader_pin
                    except OSError:
                        pass  # An ambiguous wait must then fail closed.
                else:
                    handoff = "leader_pidfd"
                    try:
                        if leader_pin is None:
                            leader_pin = os.pidfd_open(proc.pid)
                        # Native children must acknowledge their new session first.
                        if not isinstance(proc, _NativeChild):
                            signal.pidfd_send_signal(leader_pin, 0, None, _PIDFD_SIGNAL_PROCESS_GROUP)
                            group_pin = True
                    except OSError:
                        pass  # Keep the leader waitable when its group cannot be pinned.
            finally:
                if defer:
                    try:
                        signal.signal(signal.SIGINT, previous)
                    except BaseException as restore_error:
                        if pending is None:
                            raise
                        note_cleanup_failure(handoff + "_restore", restore_error)
                    if pending is not None:
                        raise pending
            if isinstance(proc, _NativeChild):
                proc.await_exec(effective_deadline)
                if trace is None and leader_pin is not None and not group_pin:
                    try:
                        signal.pidfd_send_signal(leader_pin, 0, None, _PIDFD_SIGNAL_PROCESS_GROUP)
                        group_pin = True
                    except OSError:
                        pass  # A leader-only pidfd remains usable on Linux 6.8.
                # Release only after the bootstrap confirms its own session,
                # while the supervisor retains a usable retirement handle.
                proc.authorize_start(proc.signal_pin, effective_deadline)
            for stream, name, maximum in (
                (proc.stdout, "stdout_bytes", limits.stdout_bytes),
                (proc.stderr, "stderr_bytes", limits.stderr_bytes),
            ):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, (name, maximum))
            while True:
                output_error, written, disk_pending = output.poll()
                receipt.update(written)
                if output_error is not None:
                    raise output_error
                _require(not output.done.is_set(), "native_execution_failed")
                events = 0
                if trace is not None:
                    _require(time.monotonic() < effective_deadline, "deadline_exceeded")
                    leader_may_be_reaped = True
                    events = trace.drain()
                    leader_may_be_reaped = trace.leader_exit is not None
                pause = (0 if events else 0.001) if trace is not None else 0.025
                for key, _ in selector.select(timeout=pause):
                    # Backpressure pauses pipe reads, never clock/ownership
                    # monitoring. The sole producer cannot race another put.
                    if not output.can_accept():
                        break
                    part = os.read(key.fileobj.fileno(), 65536)
                    if not part:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                        continue
                    name, maximum = key.data
                    remaining = max(0, maximum - accepted_output[name])
                    if remaining:
                        output.submit(name, part[:remaining])
                        accepted_output[name] += min(remaining, len(part))
                    if len(part) > remaining:
                        code = code or "resource_limit_exceeded"
                just_reaped = False
                if not reaped:
                    if trace is not None:
                        if trace.leader_exit is not None:
                            reaped, just_reaped, usage = True, True, trace.leader_usage
                            proc.returncode = trace.leader_exit
                            receipt["exit_code"] = proc.returncode
                    else:
                        pid, _, _ = wait_untraced()
                        if pid:
                            members = None  # A pre-wait sample cannot establish that the group is empty now.
                            just_reaped = True
                now = time.monotonic()
                if now - last_usage >= 0.025 or just_reaped or retained_sample is not None:
                    group_rss, group_cpu, members = group_sample()
                    last_usage = now
                    receipt["peak_sampled_group_rss_bytes"] = max(receipt["peak_sampled_group_rss_bytes"], group_rss)
                    if group_rss > limits.rss_bytes or group_cpu > cpu_limit:
                        code = code or "resource_limit_exceeded"
                if time.monotonic() >= effective_deadline:
                    code = code or "deadline_exceeded"
                if (reaped and members) or (retained_terminal and members and any(pid != proc.pid for pid in members)):
                    code = code or "native_execution_failed"
                if not disk_pending and time.monotonic() - last_disk >= 0.1:
                    output.request_disk()
                    last_disk = time.monotonic()
                if code and reaped and trace is not None and trace.tids:
                    # Retire the remaining tracees while the cleanup budget is available.
                    raise _Failure(code)
                if code and killed_at is None:
                    killed_at = time.monotonic()
                    cleanup_deadline = killed_at + 5
                    signal_owned_group(signal.SIGTERM)
                if killed_at is not None and time.monotonic() - killed_at > 1:
                    signal_owned_group(signal.SIGKILL)
                if reaped and not selector.get_map() and not members and (trace is None or not trace.tids):
                    retirement_confirmed = (trace is None and final_group_sample is not None
                                            and final_group_sample[2] == [])
                    break
                if cleanup_deadline is not None and time.monotonic() >= cleanup_deadline:
                    raise _Failure(code or "native_execution_failed")
            # A retained refusal has no successful output to make durable.
            # Classify a known nonzero exit before additional flush or fsync.
            if code is None and receipt["exit_code"] not in (None, 0):
                code = ("resource_limit_exceeded"
                        if receipt["exit_code"] in (-signal.SIGXCPU, -signal.SIGXFSZ)
                        else "native_execution_failed")
            if code is not None:
                raise _Failure(code)
            if trace is not None:
                trace.finish()
                retirement_confirmed = True
            _require(retirement_confirmed, "native_execution_failed")
            output.request_finish()
            while not output.done.wait(min(0.01, _remaining(effective_deadline))):
                output_error, _, _ = output.poll()
                if output_error is not None:
                    raise output_error
            output_error, written, _ = output.poll()
            receipt.update(written)
            if output_error is not None:
                raise output_error
            _remaining(effective_deadline)
            _require(output.success and output.resources_closed
                     and written == accepted_output, "native_execution_failed")
            # The child has been exactly retired and all file I/O completed.
            # Finish the worker's thread epilogue under the same deadline so
            # the next sequential command cannot overlap a living worker.
            while output.thread.is_alive():
                output.thread.join(timeout=min(0.01, _remaining(effective_deadline)))
            _remaining(effective_deadline)
        _require(usage is not None, "native_execution_failed")
        receipt["final_maxrss_bytes"] = int(usage.ru_maxrss) * 1024
        receipt["user_seconds"], receipt["system_seconds"] = usage.ru_utime, usage.ru_stime
        if receipt["final_maxrss_bytes"] > limits.rss_bytes or usage.ru_utime + usage.ru_stime > cpu_limit:
            code = code or "resource_limit_exceeded"
        if time.monotonic() >= effective_deadline:
            code = code or "deadline_exceeded"
        if receipt["exit_code"] != 0:
            if receipt["exit_code"] in (-signal.SIGXCPU, -signal.SIGXFSZ):
                code = code or "resource_limit_exceeded"
            code = code or "native_execution_failed"
        _require(code is None, code or "native_execution_failed")
        # The completed I/O owner performed the final disk observation and
        # closed its files. No live-child path performs workspace I/O here.
        _require(output.success and retirement_confirmed, "native_execution_failed")
        _remaining(deadline)
        _remaining(effective_deadline)
        receipt["status"] = "PASS"
    except BaseException as error:
        initiating_error = error
        if output is not None:
            try:
                output.stop()
            except BaseException as stop_error:
                note_cleanup_failure("output_stop", stop_error)
        if birth_owner[0] is not None:
            birth_child, birth_result = birth_owner[0]
            if (proc is None or proc is birth_child) and birth_result[0] > 0 and birth_result[1] >= 0:
                # Recover ownership even if _launch_native never returned or
                # cancellation interrupted the caller's assignment. The normal
                # pre-ACK cleanup below uses this birth pidfd and its single
                # existing five-second allowance; no target grant was issued.
                proc = birth_child
                proc.pid, proc.signal_pin = birth_result
                if leader_pin is None:
                    leader_pin = proc.signal_pin
        cause = output_body_failure if output_body_failure is not None else error
        diagnostic = code or (cause.code if isinstance(cause, _Failure) else "native_execution_failed")
        receipt["diagnostic"] = diagnostic
        if proc is not None:
            if isinstance(proc, _NativeChild):
                # EOF refuses target exec even if both direct pins failed.
                try:
                    proc.start_owner.close()
                except BaseException as close_error:
                    note_cleanup_failure("launch_start_close", close_error)
            if cleanup_deadline is None:
                start_cleanup = killed_at if killed_at is not None else cleanup_time()
                if start_cleanup is not None:
                    cleanup_deadline = start_cleanup + 5
            require_retirement_time = False
            allow_cutoff_wait = False
            ambiguous_direct_wait = (trace is None and group_pin and leader_may_be_reaped
                                     and final_group_sample is None and not reaped)

            for attempt in range(2):
                if ambiguous_direct_wait:
                    now = cleanup_time(retry_before=cleanup_deadline) if cleanup_deadline is not None else None
                    if now is None or now >= cleanup_deadline:
                        require_retirement_time = True
                        break
                    try:
                        # The proved group-scoped pidfd still addresses its
                        # original members even if wait4 consumed the leader.
                        signal.pidfd_send_signal(leader_pin, signal.SIGKILL, None, _PIDFD_SIGNAL_PROCESS_GROUP)
                    except ProcessLookupError:
                        pass  # No signalable member. Prove retirement separately.
                    except (KeyboardInterrupt, SystemExit) as pin_error:
                        note_cleanup_failure("signal_group", pin_error)
                        require_retirement_time = True
                        continue
                    except (OSError, _Failure) as pin_error:
                        note_cleanup_failure("signal_group", pin_error)
                    break
                try:
                    signal_owned_group(signal.SIGKILL)
                except (KeyboardInterrupt, SystemExit) as cleanup_error:
                    note_cleanup_failure("signal_group", cleanup_error)
                    # A second attempt is safe while this unreaped direct child
                    # still owns the group ID and the original cleanup budget lasts.
                    if attempt == 0 and not leader_may_be_reaped and cleanup_deadline is not None:
                        retry_at = cleanup_time(retry_before=cleanup_deadline)
                        if retry_at is not None and retry_at < cleanup_deadline:
                            continue
                        # The existing untraced contract allows one nonblocking
                        # observation exactly at the cutoff after a single
                        # interrupted signal and an uninterrupted clock read.
                        allow_cutoff_wait = trace is None and not reaped and retry_at == cleanup_deadline
                    require_retirement_time = True
                except (OSError, _Failure) as cleanup_error:
                    note_cleanup_failure("signal_group", cleanup_error)
                break
            if trace is not None and not retired_before_session:
                try:
                    _require(cleanup_deadline is not None, "native_execution_failed")
                    if not trace_registered:
                        # start() performs no waits. Popen still owns this live
                        # or waitable leader, including a bootstrap at a ptrace stop.
                        trace.leader = proc.pid
                        trace.tids.add(proc.pid)
                        trace.owned_tids.add(proc.pid)
                        trace.created_tracees = max(trace.created_tracees, len(trace.owned_tids))
                    if require_retirement_time:
                        trace.kill_and_reap(cleanup_deadline, require_time_on_entry=True)
                    else:
                        trace.kill_and_reap(cleanup_deadline)
                except (OSError, _Failure, KeyboardInterrupt, SystemExit) as cleanup_error:
                    note_cleanup_failure("kill_and_reap", cleanup_error)
                    trace_reaping_verified = getattr(trace, "retirement_verified", False)
                else:
                    trace_reaping_verified = trace.leader is not None and trace.leader_exit is not None
                usage = trace.leader_usage
                proc.returncode = trace.leader_exit
                reaped = proc.returncode is not None
                receipt["exit_code"] = proc.returncode
            else:
                wait_leader, wait_children, observe_group = not reaped, True, True
                # The signal retry and retirement have separate admissions.
                # Skipping a retry without a timestamp keeps the cutoff but
                # disallows the exceptional observation at or after it.
                first_observation = not require_retirement_time
                while cleanup_deadline is not None:
                    before_wait = cleanup_time(retry_before=cleanup_deadline)
                    if before_wait is None:
                        break
                    # Normal shutdown can use all of its budget with the leader
                    # reaped and one adopted child still awaiting its final wait.
                    confirm_initial_group = first_observation and reaped and before_wait >= cleanup_deadline
                    if before_wait > cleanup_deadline and not confirm_initial_group:
                        break
                    # A normal sleep may finish exactly at the cutoff. Keep
                    # that nonblocking wait and the explicit signal-retry case.
                    if (not first_observation and before_wait == cleanup_deadline
                            and retirement_cancellation is not None and not allow_cutoff_wait):
                        break
                    first_observation = False
                    wait_interrupted = False
                    if wait_children:
                        try:
                            waited, _, _ = wait_untraced(cleanup=True)
                        except ChildProcessError as cleanup_error:
                            if wait_leader:
                                note_cleanup_failure("leader_wait", cleanup_error)
                                wait_leader = False
                        except (KeyboardInterrupt, SystemExit) as cleanup_error:
                            # wait4 may already have consumed a child's status.
                            remaining_group_member_ids = None
                            note_cleanup_failure("group_child_wait", cleanup_error)
                            wait_interrupted = True
                            wait_leader = wait_leader and not reaped
                        except (OSError, _Failure) as cleanup_error:
                            note_cleanup_failure("group_child_wait", cleanup_error)
                            wait_children = wait_leader = False
                        else:
                            if waited:
                                # Only a fresh scan can describe group membership
                                # after a child status has been consumed.
                                remaining_group_member_ids = None
                            if waited == proc.pid:
                                wait_leader = False
                    confirm_initial_group = confirm_initial_group and not wait_interrupted
                    if observe_group:
                        if not confirm_initial_group:
                            before_scan = cleanup_time(retry_before=cleanup_deadline)
                            if before_scan is None or before_scan > cleanup_deadline or (
                                    require_retirement_time and before_scan == cleanup_deadline and not allow_cutoff_wait):
                                break
                        try:
                            _, _, remaining_group_member_ids = group_sample()
                        except (KeyboardInterrupt, SystemExit) as cleanup_error:
                            remaining_group_member_ids = None
                            note_cleanup_failure("group_observation", cleanup_error)
                        except (OSError, _Failure) as cleanup_error:
                            remaining_group_member_ids = None
                            note_cleanup_failure("group_observation", cleanup_error)
                            observe_group = False
                        else:
                            if remaining_group_member_ids == []:
                                if not confirm_initial_group:
                                    after_scan = cleanup_time(retry_before=cleanup_deadline)
                                    if after_scan is None or after_scan > cleanup_deadline:
                                        break
                                group_exit_verified = True
                                observe_group = False
                    if not wait_leader and not observe_group and not wait_interrupted:
                        break
                    before_sleep = cleanup_time()
                    if before_sleep is None or before_sleep >= cleanup_deadline:
                        break
                    try:
                        time.sleep(min(0.01, cleanup_deadline - before_sleep))
                    except (KeyboardInterrupt, SystemExit) as cleanup_error:
                        note_cleanup_failure("group_wait", cleanup_error)
                if retired_before_session and trace is not None and reaped:
                    # Only the direct child was registered. No traced executor
                    # ran before the kernel delivered the signal.
                    trace.tids.discard(proc.pid)
                    trace.leader_exit, trace.leader_usage = proc.returncode, usage
                    trace_reaping_verified = group_exit_verified
                if wait_leader:
                    note_cleanup_failure("leader_wait", _Failure("native_execution_failed"))
                if observe_group:
                    note_cleanup_failure("group_wait", _Failure("native_execution_failed"))
            retirement_confirmed = retirement_confirmed or (reaped and (
                (isinstance(proc, _NativeChild) and not proc.bootstrap_ready and retired_before_session)
                or trace_reaping_verified or (trace is None and group_exit_verified)))
            if usage is not None:
                receipt["final_maxrss_bytes"] = int(usage.ru_maxrss) * 1024
                receipt["user_seconds"], receipt["system_seconds"] = usage.ru_utime, usage.ru_stime
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            initiating_error = error
            raise
        if isinstance(error, _Failure) and error.code == diagnostic:
            initiating_error = error
            raise
        initiating_error = _Failure(diagnostic)
        raise initiating_error from None
    finally:
        # A refused reservation acquired no command resources and must not
        # overwrite the receipt of the owner that still holds this slot.
        # Observe identity before finish() permits a later owner to replace it.
        published_custody = _NATIVE_CUSTODY_SLOT[0] is custody
        active_error = initiating_error
        # An interruption during group cleanup may already be unwinding this
        # command. A successful command can run inside an unrelated caller's except.
        escaping_error = sys.exc_info()[1] if active_error is not None else None
        finalization_error = None
        if retirement_cancellation is None and isinstance(escaping_error, (KeyboardInterrupt, SystemExit)):
            retirement_cancellation = escaping_error
        finished = cleanup_time()
        receipt["wall_seconds"] = round(finished - started, 6) if finished is not None else None
        cleanup_cancellation = retirement_cancellation
        if cleanup_cancellation is not None:
            receipt["status"] = "FAIL"
            receipt.setdefault("diagnostic", "native_execution_failed")
        if proc is not None:
            # Native parent pipes and the original pidfd belong to the durable
            # capsule. It releases them only after exact retirement proof.
            closers = ([] if isinstance(proc, _NativeChild) else
                       [(proc.stdout.close, "stdout_close"), (proc.stderr.close, "stderr_close")])
            if not isinstance(proc, _NativeChild) and leader_pin is not None:
                closers.append((lambda: os.close(leader_pin), "leader_pidfd_close"))
            custody.compatibility_handles_closed = not isinstance(proc, _NativeChild)
            for close, stage in closers:
                try:
                    close()
                except BaseException as cleanup_error:
                    custody.compatibility_handles_closed = False
                    note_cleanup_failure(stage, cleanup_error)
                    receipt["status"] = "FAIL"
                    receipt.setdefault("diagnostic", "native_execution_failed")
                    if isinstance(cleanup_error, (KeyboardInterrupt, SystemExit)) and cleanup_cancellation is None:
                        cleanup_cancellation = cleanup_error
                    if active_error is None and finalization_error is None:
                        finalization_error = cleanup_error
        if trace is not None:
            for stage in ("trace_receipt",):
                try:
                    receipt["runtime_binding"] = trace.receipt()
                except BaseException as cleanup_error:
                    note_cleanup_failure(stage, cleanup_error)
                    if isinstance(cleanup_error, (KeyboardInterrupt, SystemExit)) and cleanup_cancellation is None:
                        cleanup_cancellation = cleanup_error
                    receipt["status"] = "FAIL"
                    receipt.setdefault("diagnostic", cleanup_error.code
                                       if isinstance(cleanup_error, _Failure) else "native_execution_failed")
                    if active_error is None and finalization_error is None:
                        finalization_error = cleanup_error
        if output is not None:
            # Completion publishes the final error and close records. Observe
            # it once before polling so the same observation governs all three;
            # an unfinished writer is never awaited by this refusal path.
            output_done = output.done.is_set()
            output_error, written, _ = output.poll()
            receipt.update(written)
            receipt["output_transfer"] = {
                "complete": output_done and output.success,
                "resources_closed": output_done and output.resources_closed,
            }
            if output_error is not None:
                receipt["status"] = "FAIL"
                receipt.setdefault("diagnostic", "native_execution_failed")
                if isinstance(output_error, (KeyboardInterrupt, SystemExit)) and cleanup_cancellation is None:
                    cleanup_cancellation = output_error
                if active_error is None and finalization_error is None:
                    finalization_error = output_error
            if output_done:
                for stage, close_error in output.close_failures:
                    note_cleanup_failure(stage, close_error)
                    if isinstance(close_error, (KeyboardInterrupt, SystemExit)) and cleanup_cancellation is None:
                        cleanup_cancellation = close_error
            if not output_done or not output.resources_closed:
                receipt["status"] = "FAIL"
                receipt.setdefault("diagnostic", "native_execution_failed")
        try:
            custody_failures = custody.finish(retirement_verified=retirement_confirmed,
                                              proc=proc, trace=trace)
        except BaseException as custody_error:
            custody_failures = [("custody_finalize", custody_error)]
        for stage, close_error in custody_failures:
            note_cleanup_failure(stage, close_error)
            receipt["status"] = "FAIL"
            receipt.setdefault("diagnostic", "native_execution_failed")
            if isinstance(close_error, (KeyboardInterrupt, SystemExit)) and cleanup_cancellation is None:
                cleanup_cancellation = close_error
            if active_error is None and finalization_error is None:
                finalization_error = close_error
        if not (custody.retirement_verified and custody.launch_resources_closed
                and custody.trace_closed):
            receipt["status"] = "FAIL"
            receipt.setdefault("diagnostic", "native_execution_failed")
            if active_error is None and finalization_error is None:
                finalization_error = _Failure("native_execution_failed")
        if cleanup_errors:
            receipt["cleanup_failure"] = {
                "status": "FAIL", "errors": cleanup_errors,
                "reaping_verified": trace_reaping_verified,
                "remaining_tracee_ids": sorted(trace.tids) if trace is not None else None,
                "remaining_tracees": len(trace.tids) if trace is not None else None,
                "remaining_group_member_ids": (
                    sorted(remaining_group_member_ids) if remaining_group_member_ids is not None else None),
                "remaining_group_members": (
                    len(remaining_group_member_ids) if remaining_group_member_ids is not None else None),
                "group_exit_verified": group_exit_verified if trace is None else None,
                "unreaped_leader_pid": proc.pid if proc is not None and not reaped else None,
            }
            if omitted_errors:
                receipt["cleanup_failure"]["omitted_errors"] = omitted_errors
        first_cancellation = (active_error if isinstance(active_error, (KeyboardInterrupt, SystemExit))
                              else cleanup_cancellation)
        preserved_error = (first_cancellation if first_cancellation is not None else
                           active_error if active_error is not None else finalization_error)
        if preserved_error is not None:
            try:
                notes = getattr(preserved_error, "__notes__", [])
                if type(notes) is list:
                    for row in cleanup_errors[:max(0, 8 - len(notes))]:
                        preserved_error.add_note("_run_native." + row["stage"] + ": "
                                                 + row["exception_type"][:64])
            except BaseException:
                pass
        try:
            # Leave room for the command and its final retirement evidence. A
            # bounded number of rows can still exceed the remaining byte budget.
            if published_custody:
                while cleanup_errors and len(_canonical(receipt)) + 1 > _MAX_PRIVATE_JSON_BYTES:
                    cleanup_errors.pop()
                    omitted_errors += 1
                    receipt["cleanup_failure"]["omitted_errors"] = omitted_errors
                _store_command_receipt(stdout_path.with_name(stdout_path.name + ".receipt.json"),
                                       receipt, effective_deadline)
        except BaseException as storage_error:
            if preserved_error is None or (
                    isinstance(storage_error, (KeyboardInterrupt, SystemExit)) and first_cancellation is None):
                raise
            try:
                notes = getattr(preserved_error, "__notes__", [])
                if type(notes) is list and len(notes) < 8:
                    preserved_error.add_note("_run_native.receipt: " + type(storage_error).__name__[:64])
            except BaseException:
                pass
        if first_cancellation is not None and first_cancellation is not escaping_error:
            raise first_cancellation
        if finalization_error is not None:
            raise finalization_error
    return receipt


def _limits(profiles, kind, *, output=16777216, file_bytes=536870912):
    budget = profiles["alignment"]["resource_budget"]
    item = budget[kind]
    return _CommandLimits(item["address_space_bytes"], item["rss_bytes"], item["wall_seconds"],
                          output, budget["stderr_bytes"], file_bytes,
                          budget["mutable_output_bytes"], budget["min_disk_free_bytes"])


def _command(profiles, workspace, label, argv, deadline, kind="control",
             stdout_path=None, output=16777216, file_bytes=536870912, pass_fds=(), index_view=None,
             runtime_guard=None, discovery_tool=None, sort_input=None, cpu=None):
    stdout_path = stdout_path or workspace / f"{label}.stdout"
    _run_native([str(x) for x in argv], cwd=workspace, deadline=deadline,
                limits=_limits(profiles, kind, output=output, file_bytes=file_bytes),
                stdout_path=stdout_path, stderr_path=workspace / f"{label}.stderr",
                pass_fds=pass_fds, index_view=index_view, runtime_guard=runtime_guard,
                discovery_tool=discovery_tool, sort_input=sort_input, cpu=cpu,
                execution_role="DISCOVERY_ONLY" if label in ("bwa-libraries", "samtools-libraries")
                else "SCIENTIFIC_EXECUTOR")
    return stdout_path


def _sealed_copy(path, expected, deadline, *, script=False):
    row = _verify_file_identity(path, expected["sha256"], expected["size_bytes"],
                                deadline, "executor_identity_mismatch")
    _require(os.access(path, os.X_OK), "executor_unavailable")
    fd = os.memfd_create("alignment-executor", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        with _open_read(path, expected["size_bytes"], "executor_unavailable") as stream:
            content = stream.read(expected["size_bytes"] + 1)
        _require(len(content) == expected["size_bytes"] and _sha(content) == expected["sha256"],
                 "executor_identity_mismatch")
        view = memoryview(content)
        while view:
            n = os.write(fd, view)
            _require(n > 0, "executor_unavailable")
            view = view[n:]
        os.fchmod(fd, 0o700)
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS,
                    fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
        os.lseek(fd, 0, os.SEEK_SET)
        if script:
            _require(content.startswith(b"#!/bin/bash\n"), "executor_identity_mismatch")
        else:
            _require(content[:6] == b"\x7fELF\x02\x01" and content[18:20] == b"\x3e\x00",
                     "executor_identity_mismatch")
        return fd, row
    except BaseException:
        try:
            os.close(fd)
        except BaseException:
            pass
        raise


def _cgroup_memory_headroom():
    """Read applicable unified-hierarchy limits; unexplained absence is a refusal."""
    try:
        membership = Path("/proc/self/cgroup").read_text().splitlines()
        _require(not any("memory" in line.split(":", 2)[1].split(",")
                         for line in membership if not line.startswith("0::")), "resource_unavailable")
        rows = [line.split(":", 2)[2] for line in membership if line.startswith("0::")]
        _require(len(rows) == 1 and ".." not in Path(rows[0]).parts, "resource_unavailable")
        mounts = []
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            left, right = line.split(" - ", 1)
            if right.split()[0] == "cgroup2":
                fields = left.split()
                unescape = lambda text: re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), text)
                mounts.append((Path(unescape(fields[3])), Path(unescape(fields[4]))))
        _require(len(mounts) == 1, "resource_unavailable")
        mount_root, top = mounts[0]
        try:
            current = top / Path(rows[0]).relative_to(mount_root)
        except ValueError:
            raise _Failure("resource_unavailable") from None
        ceilings = []
        while True:
            _require((current == top or top in current.parents) and current.is_dir(),
                     "resource_unavailable")
            # Successful enumeration and interface reads distinguish observed absence
            # from inaccessible hierarchy state. No controller configuration is changed.
            entries = set(os.listdir(current))
            (current / "cgroup.controllers").read_text()
            cap_path, used_path = current / "memory.max", current / "memory.current"
            if current == top:
                # Namespace roots still expose the non-root interfaces. Only the
                # genuine hierarchy root can prove that no ancestor is hidden.
                _require(mount_root == Path("/")
                         and not {"cgroup.type", "memory.max", "memory.current"} & entries,
                         "resource_unavailable")
            elif "memory.max" in entries:
                _require("memory.current" in entries, "resource_unavailable")
                cap, used = cap_path.read_text().strip(), used_path.read_text().strip()
                _require(used.isdigit() and (cap == "max" or cap.isdigit()), "resource_unavailable")
                if cap != "max":
                    ceilings.append(int(cap) - int(used))
            else:
                # A controller disabled for this parent's immediate children adds
                # no child limit; applicable ancestor limits are still read below.
                parent_controls = (current.parent / "cgroup.subtree_control").read_text().split()
                _require("memory" not in parent_controls and "memory.current" not in entries
                         and (current / "cgroup.type").read_text().strip() == "domain",
                         "resource_unavailable")
            if current == top:
                break
            current = current.parent
        return ceilings
    except (OSError, ValueError, IndexError):
        raise _Failure("resource_unavailable") from None


def _capacity(workspace, profiles, *, index_view=None):
    budget = profiles["alignment"]["resource_budget"]
    values = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        if key == "MemAvailable":
            values[key] = int(value.split()[0]) * 1024
    _require(values.get("MemAvailable", 0) >= budget["min_mem_available_bytes"], "resource_unavailable")
    _require(all(x >= budget["min_mem_available_bytes"] for x in _cgroup_memory_headroom()), "resource_unavailable")
    _require(shutil.disk_usage(workspace).free >= budget["min_disk_free_bytes"]
             and _owned_size(workspace, index_view=index_view) <= budget["mutable_output_bytes"],
             "resource_unavailable")


def _verify_index_fd(fd, expected, deadline):
    """Hash the retained file object, independently of its original pathname."""
    code = "index_identity_mismatch"
    try:
        before_stat = os.fstat(fd)
        before = _fingerprint(before_stat)
        _require(stat.S_ISREG(before_stat.st_mode)
                 and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY
                 and before[2] == expected["size_bytes"], code)
        if "fingerprint" in expected:
            _require(before == expected["fingerprint"], code)
        digest, count = hashlib.sha256(), 0
        while True:
            _remaining(deadline)
            part = os.pread(fd, 1048576, count)
            if not part:
                break
            count += len(part)
            _require(count <= expected["size_bytes"], code)
            digest.update(part)
        _require(before == _fingerprint(os.fstat(fd))
                 and count == expected["size_bytes"] and digest.hexdigest() == expected["sha256"], code)
        return {"sha256": digest.hexdigest(), "size_bytes": count, "fingerprint": before}
    except OSError:
        raise _Failure(code) from None


@dataclass(repr=False)
class _IndexView:
    directory: Path
    parent_fd: int
    directory_fd: int
    parent_identity: tuple
    directory_identity: tuple
    members: tuple
    link_identities: dict
    retired: bool = False
    closed: bool = False

    @property
    def prefix(self):
        return Path(f"/proc/self/fd/{self.directory_fd}/index")

    @property
    def fds(self):
        return tuple(fd for _, fd, _ in self.members) + (self.directory_fd,)

    def allowed_links(self, root):
        """Only these owned link inodes and live read-only descriptors are allowed."""
        code = "index_identity_mismatch"
        _require(not self.retired and not self.closed and self.directory.parent == Path(root)
                 and self.directory.resolve() == self.directory, code)
        _require(_fingerprint(os.fstat(self.parent_fd))[:2] == self.parent_identity
                 == _fingerprint(Path(root).lstat())[:2], code)
        _require(_fingerprint(os.fstat(self.directory_fd)) == self.directory_identity
                 == _fingerprint(os.stat(self.directory.name, dir_fd=self.parent_fd, follow_symlinks=False)), code)
        names = {"index" + suffix for suffix in INDEX_SUFFIXES}
        _require(tuple(suffix for suffix, _, _ in self.members) == INDEX_SUFFIXES
                 and set(self.link_identities) == names and set(os.listdir(self.directory_fd)) == names, code)
        result = {}
        for suffix, fd, expected in self.members:
            name, target = "index" + suffix, f"/proc/self/fd/{fd}"
            observed = os.stat(name, dir_fd=self.directory_fd, follow_symlinks=False)
            _require(stat.S_ISLNK(observed.st_mode)
                     and _fingerprint(observed) == self.link_identities[name]
                     and os.readlink(name, dir_fd=self.directory_fd) == target
                     and _fingerprint(os.fstat(fd)) == expected["fingerprint"]
                     and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY, code)
            result[self.directory / name] = (target, fd, expected["fingerprint"], self.link_identities[name])
        return result

    def verify(self, deadline):
        _require(not self.closed, "index_identity_mismatch")
        for _, fd, expected in self.members:
            _require(_verify_index_fd(fd, expected, deadline) == expected, "index_identity_mismatch")

    def check_identities(self):
        _require(not self.closed, "index_identity_mismatch")
        for _, fd, expected in self.members:
            _require(_fingerprint(os.fstat(fd)) == expected["fingerprint"], "index_identity_mismatch")

    def retire(self):
        """Remove only the recorded links and directory; keep member FDs open."""
        if self.retired:
            return
        code = "index_identity_mismatch"
        _require(not self.closed and _fingerprint(os.fstat(self.directory_fd))[:2]
                 == self.directory_identity[:2], code)
        os.fchmod(self.directory_fd, 0o700)
        failed = False
        unlink_error, notes = None, []
        targets = {"index" + suffix: f"/proc/self/fd/{fd}" for suffix, fd, _ in self.members}
        for name, expected in self.link_identities.items():
            try:
                observed = os.stat(name, dir_fd=self.directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if (not stat.S_ISLNK(observed.st_mode) or _fingerprint(observed) != expected
                    or os.readlink(name, dir_fd=self.directory_fd) != targets[name]):
                failed = True
                continue
            try:
                os.unlink(name, dir_fd=self.directory_fd)
            except OSError as error:
                if unlink_error is None:
                    unlink_error = error
                if len(notes) < 8:
                    notes.append("_IndexView.unlink: " + type(error).__name__[:64])
        if unlink_error is not None:
            try:
                retained = getattr(unlink_error, "__notes__", [])
                if type(retained) is list:
                    for note in notes[:max(0, 8 - len(retained))]:
                        unlink_error.add_note(note)
            except BaseException:
                pass
            raise unlink_error
        _require(not failed and not os.listdir(self.directory_fd), code)
        _require(_fingerprint(os.stat(self.directory.name, dir_fd=self.parent_fd, follow_symlinks=False))[:2]
                 == self.directory_identity[:2], code)
        os.rmdir(self.directory.name, dir_fd=self.parent_fd)
        self.retired = True

    def close(self):
        if self.closed:
            return
        failure, notes = None, []
        try:
            self.retire()
        except BaseException as error:
            # Unfamiliar entries stay in place; their retention is not success.
            failure = error
            notes.append("_IndexView.retire: " + type(error).__name__[:64])
        finally:
            owned_fds = tuple(dict.fromkeys((*self.fds, self.parent_fd)))
            self.closed = True
            self.members = ()
            self.directory_fd = self.parent_fd = None
            for fd in owned_fds:
                try:
                    os.close(fd)
                except BaseException as error:
                    if failure is None or (isinstance(error, (KeyboardInterrupt, SystemExit))
                                           and not isinstance(failure, (KeyboardInterrupt, SystemExit))):
                        failure = error
                    if len(notes) < 8:
                        notes.append("_IndexView.close: " + type(error).__name__[:64])
        target = failure
        if target is not None:
            try:
                retained = getattr(target, "__notes__", [])
                if type(retained) is list:
                    for note in notes[:max(0, 8 - len(retained))]:
                        target.add_note(note)
            except BaseException:
                pass
        if failure is not None:
            raise failure


def _bind_index_view(index_prefix, workspace, expected_files, deadline):
    """Keep the five verified objects open; construct a private FD-backed prefix."""
    prefix, workspace = Path(index_prefix), Path(workspace)
    _index_inventory(prefix)
    members, view = [], None
    directory, parent_fd, directory_fd, directory_identity = None, None, None, None
    try:
        for suffix in INDEX_SUFFIXES:
            path = Path(str(prefix) + suffix)
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                identity = _verify_index_fd(fd, expected_files[suffix], deadline)
                _require(_fingerprint(path.lstat()) == identity["fingerprint"], "index_identity_mismatch")
            except BaseException as error:
                failure = _Failure("index_identity_mismatch") if isinstance(error, OSError) else error
                owned_fd, fd = fd, None
                try:
                    os.close(owned_fd)
                except BaseException as cleanup_error:
                    try:
                        notes = getattr(failure, "__notes__", [])
                        if type(notes) is list and len(notes) < 8:
                            failure.add_note("_bind_index_view.current_close: "
                                             + type(cleanup_error).__name__[:64])
                    except BaseException:
                        pass
                if failure is error:
                    raise
                raise failure from None
            members.append((suffix, fd, identity))
        parent_fd = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        directory = Path(tempfile.mkdtemp(prefix="index-view-", dir=workspace))
        directory_identity = _fingerprint(directory.lstat())
        directory_fd = os.open(directory.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                               dir_fd=parent_fd)
        _require(_fingerprint(os.fstat(directory_fd)) == directory_identity, "index_identity_mismatch")
        view = _IndexView(directory, parent_fd, directory_fd, _fingerprint(os.fstat(parent_fd))[:2],
                          directory_identity, tuple(members), {})
        for suffix, fd, _ in members:
            name = "index" + suffix
            os.symlink(f"/proc/self/fd/{fd}", name, dir_fd=directory_fd)
            view.link_identities[name] = _fingerprint(os.stat(name, dir_fd=directory_fd, follow_symlinks=False))
        os.fchmod(directory_fd, 0o500)
        view.directory_identity = _fingerprint(os.fstat(directory_fd))
        view.allowed_links(workspace)
        _private_json(workspace / "verified-index-view.json", {
            "original_prefix": str(prefix), "native_prefix": str(view.prefix),
            "members": [{"suffix": suffix, "fd": fd, **identity} for suffix, fd, identity in members],
            "index_copied": False, "index_rebuilt": False,
        })
        return view
    except BaseException as error:
        failure = _Failure("index_identity_mismatch") if isinstance(error, OSError) else error
        notes = []
        if view is not None:
            try:
                view.close()
            except BaseException as cleanup_error:
                notes.append("_bind_index_view.view_close: " + type(cleanup_error).__name__[:64])
        else:
            if directory is not None and parent_fd is not None and directory_identity is not None:
                try:
                    _require(_fingerprint(os.stat(directory.name, dir_fd=parent_fd, follow_symlinks=False))[:2]
                             == directory_identity[:2], "index_identity_mismatch")
                    os.rmdir(directory.name, dir_fd=parent_fd)
                except BaseException as cleanup_error:
                    notes.append("_bind_index_view.directory_cleanup: "
                                 + type(cleanup_error).__name__[:64])
            owned_fds = tuple(dict.fromkeys(
                fd for fd in [item[1] for item in members] + [directory_fd, parent_fd]
                if fd is not None))
            members, directory_fd, parent_fd = [], None, None
            for fd in owned_fds:
                try:
                    os.close(fd)
                except BaseException as cleanup_error:
                    if len(notes) < 8:
                        notes.append("_bind_index_view.registered_close: "
                                     + type(cleanup_error).__name__[:64])
        try:
            retained = getattr(failure, "__notes__", [])
            if type(retained) is list:
                for note in notes[:max(0, 8 - len(retained))]:
                    failure.add_note(note)
        except BaseException:
            pass
        if failure is error:
            raise
        raise failure from None


@dataclass(repr=False)
class _ObservedResources:
    contigs: tuple[tuple[str, int], ...]
    reference_binding: dict
    executor_binding: dict
    identities: tuple
    index_prefix: Path
    executable_fds: tuple[int, int]
    index_view: _IndexView | None = None
    runtime_guards: dict | None = None
    cpu: int | None = None

    def close(self):
        index_view, self.index_view = self.index_view, None
        runtime_fds = tuple(guard.loader_fd for guard in (self.runtime_guards or {}).values())
        owned_fds = tuple(dict.fromkeys((*self.executable_fds, *runtime_fds)))
        self.executable_fds, self.runtime_guards = (), None
        failure, notes = None, []
        if index_view is not None:
            try:
                index_view.close()
            except BaseException as error:
                failure = error
                notes.append("_ObservedResources.index_close: " + type(error).__name__[:64])
        for fd in owned_fds:
            try:
                os.close(fd)
            except BaseException as error:
                if failure is None or (isinstance(error, (KeyboardInterrupt, SystemExit))
                                       and not isinstance(failure, (KeyboardInterrupt, SystemExit))):
                    failure = error
                if len(notes) < 8:
                    notes.append("_ObservedResources.close: " + type(error).__name__[:64])
        target = failure
        if target is not None:
            try:
                retained = getattr(target, "__notes__", [])
                if type(retained) is list:
                    for note in notes[:max(0, 8 - len(retained))]:
                        target.add_note(note)
            except BaseException:
                pass
        if failure is not None:
            raise failure


def _index_inventory(prefix):
    _require(prefix.is_absolute() and prefix.parent.resolve() == prefix.parent, "index_identity_mismatch")
    expected = {prefix.name + suffix for suffix in INDEX_SUFFIXES}
    actual = {p.name for p in prefix.parent.iterdir() if p.name.startswith(prefix.name + ".")}
    _require(actual == expected, "index_identity_mismatch")


def _observe_resources(resources: AlignmentResources, workspace: Path, deadline: float, profiles: dict):
    _require(type(resources) is AlignmentResources, "resource_unavailable")
    executor, reference = profiles["executor"], profiles["reference"]
    platform_profile = executor["platform"]
    _require(platform.system() == platform_profile["system"]
             and platform.machine() == platform_profile["machine"]
             and sys.byteorder == platform_profile["byte_order"], "executor_unavailable")
    try:
        cpu = min(os.sched_getaffinity(0))
    except (OSError, ValueError):
        raise _Failure("executor_unavailable") from None
    blocks = Path("/proc/cpuinfo").read_text().split("\n\n")
    flag_sets = []
    for block in blocks:
        fields = dict(line.split(":", 1) for line in block.splitlines() if ":" in line)
        fields = {k.strip(): v.strip() for k, v in fields.items()}
        if fields.get("processor") == str(cpu):
            flag_sets.append(set(fields.get("flags", "").split()))
    _require(len(flag_sets) == 1 and set(platform_profile["required_cpu_flags"]) <= flag_sets[0],
             "executor_unavailable")
    identities, fds, index_view = [], [], None
    paths = {"bwa": Path(resources.bwa_executable), "samtools": Path(resources.samtools_executable)}
    try:
        for name in ("bwa", "samtools"):
            _require(paths[name].is_absolute() and paths[name].resolve() == paths[name], "executor_unavailable")
            fd, observed = _sealed_copy(paths[name], executor["executors"][name], deadline)
            fds.append(fd)
            identities.append((paths[name], observed, "executor_identity_mismatch"))
        ldd = Path("/usr/bin/ldd")
        lp = executor["system_tools"]["ldd"]
        expected_libraries = {row["soname"]: row for row in executor["runtime_libraries"]}
        found, library_paths = {}, {}
        ldd_fd, ldd_identity = _sealed_copy(ldd, lp, deadline, script=True)
        discovery_error = None
        try:
            identities.append((ldd, ldd_identity, "executor_identity_mismatch"))
            for name in ("bwa", "samtools"):
                fd = fds[0 if name == "bwa" else 1]
                output = _command(profiles, workspace, f"{name}-libraries",
                                  [f"/proc/self/fd/{ldd_fd}", f"/proc/self/fd/{fd}"], deadline,
                                  pass_fds=(ldd_fd, fd), discovery_tool=(ldd_fd, lp), cpu=cpu)
                text = _read_bounded(output, 1048576, "executor_identity_mismatch").decode("ascii")
                names = []
                for raw in text.splitlines():
                    line = raw.strip()
                    if not line or line.startswith("linux-vdso.so.1 "):
                        continue
                    _require("not found" not in line, "executor_unavailable")
                    match = re.match(r"(\S+)\s+=>\s+(/\S+)\s+\(", line)
                    if match:
                        soname, lexical = match.group(1), Path(match.group(2))
                    else:
                        match = re.match(r"(/\S+)\s+\(", line)
                        _require(match is not None, "executor_identity_mismatch")
                        lexical = Path(match.group(1))
                        soname = lexical.name
                    resolved = lexical.resolve(strict=True)
                    _require(soname in expected_libraries and soname not in names
                             and any(p in resolved.parents for p in (Path("/usr/lib"), Path("/lib"))),
                             "executor_identity_mismatch")
                    wanted = expected_libraries[soname]
                    observed = _verify_file_identity(resolved, wanted["sha256"], wanted["size_bytes"],
                                                     deadline, "executor_identity_mismatch")
                    names.append(soname)
                    row = {"soname": soname, "size_bytes": observed["size_bytes"], "sha256": observed["sha256"]}
                    _require(soname not in found or found[soname] == row, "executor_identity_mismatch")
                    found[soname] = row
                    library_paths[soname] = resolved
                    identities.append((resolved, observed, "executor_identity_mismatch"))
                _require(sorted(names) == executor["runtime_library_sets"][name], "executor_identity_mismatch")
        except BaseException as error:
            discovery_error = error
            raise
        finally:
            try:
                os.close(ldd_fd)
            except BaseException as cleanup_error:
                _finish_cleanup(discovery_error, [("_observe_resources.ldd_close", cleanup_error)])
        libraries = [found[name] for name in sorted(found)]
        library_digest = _sha(_canonical(libraries))
        _require(libraries == executor["runtime_libraries"]
                 and library_digest == executor["runtime_libraries_sha256"], "executor_identity_mismatch")
        loader_fd, _ = _sealed_copy(library_paths["ld-linux-x86-64.so.2"],
                                    expected_libraries["ld-linux-x86-64.so.2"], deadline)
        fds.append(loader_fd)
        runtime_guards = {
            name: _RuntimeGuard(loader_fd, fds[i], executor["executors"][name],
                                tuple(expected_libraries[soname] for soname in executor["runtime_library_sets"][name]),
                                library_digest)
            for i, name in enumerate(("bwa", "samtools"))
        }
        bwa_version = _command(profiles, workspace, "bwa-version", [f"/proc/self/fd/{fds[0]}", "version"],
                               deadline, pass_fds=(fds[0],), runtime_guard=runtime_guards["bwa"], cpu=cpu)
        sam_version = _command(profiles, workspace, "samtools-version",
                               [f"/proc/self/fd/{fds[1]}", "--version"], deadline, pass_fds=(fds[1],),
                               runtime_guard=runtime_guards["samtools"], cpu=cpu)
        _require(_read_bounded(bwa_version, 65536).decode("ascii").strip() == "2.2.1", "executor_identity_mismatch")
        version_text = _read_bounded(sam_version, 65536).decode("ascii")
        _require(re.search(r"^samtools 1\.25\s*$", version_text, re.M)
                 and re.search(r"^Using htslib 1\.25\s*$", version_text, re.M)
                 and "htscodecs=1.6.7" in version_text, "executor_identity_mismatch")
        resource_paths = {"fasta": Path(resources.reference_fasta), "fai": Path(resources.reference_fai),
                          "dictionary": Path(resources.reference_dictionary)}
        for name, path in resource_paths.items():
            wanted = reference[name]
            _require(path.is_absolute() and path.resolve() == path, "reference_identity_mismatch")
            observed = _verify_file_identity(path, wanted["sha256"], wanted["size_bytes"],
                                             deadline, "reference_identity_mismatch")
            identities.append((path, observed, "reference_identity_mismatch"))
        contigs = tuple((row["name"], row["length"]) for row in reference["contigs"])
        _require(len(contigs) == reference["sequence_count"]
                 and all(row["aliases"] == [row["name"]] for row in reference["contigs"]),
                 "reference_identity_mismatch")
        parsed = []
        for line in _read_bounded(resource_paths["fai"], 1048576).decode("ascii").splitlines():
            parts = line.split("\t")
            _require(len(parts) == 5 and all(x.isdigit() for x in parts[1:]), "reference_identity_mismatch")
            parsed.append((parts[0], int(parts[1])))
        _require(tuple(parsed) == contigs and max(n for _, n in contigs) < 2**29, "reference_identity_mismatch")
        dictionary = []
        for line in _read_bounded(resource_paths["dictionary"], 1048576).decode("ascii").splitlines():
            if line.startswith("@SQ\t"):
                fields = _header_fields(line.encode())
                dictionary.append((fields["SN"], int(fields["LN"])))
        _require(tuple(dictionary) == contigs, "reference_identity_mismatch")
        contig_digest = _sha(_canonical([{"name": name, "length": length} for name, length in contigs]))
        _require(contig_digest == reference["contig_dictionary_sha256"], "reference_identity_mismatch")
        prefix = Path(resources.bwa_index_prefix)
        index_view = _bind_index_view(prefix, workspace, reference["index_files"], deadline)
        index_hashes = {}
        for suffix, _, identity in index_view.members:
            identities.append((Path(str(prefix) + suffix), identity, "index_identity_mismatch"))
            index_hashes[suffix] = identity["sha256"]
        _capacity(workspace, profiles, index_view=index_view)
        reference_binding = {
            "profile_id": REFERENCE_PROFILE_ID, "profile_sha256": PROFILE_FILES["reference"][1],
            "fasta_sha256": reference["fasta"]["sha256"], "fai_sha256": reference["fai"]["sha256"],
            "dictionary_sha256": reference["dictionary"]["sha256"], "index_files": index_hashes,
            "contig_dictionary_sha256": contig_digest,
        }
        executor_binding = {
            "profile_id": EXECUTOR_PROFILE_ID, "profile_sha256": PROFILE_FILES["executor"][1],
            "bwa_sha256": executor["executors"]["bwa"]["sha256"],
            "samtools_sha256": executor["executors"]["samtools"]["sha256"],
            "runtime_libraries_sha256": library_digest,
            "zlib_compile_version": zlib.ZLIB_VERSION,
            "zlib_runtime_version": zlib.ZLIB_RUNTIME_VERSION,
        }
        return _ObservedResources(contigs, reference_binding, executor_binding,
                                  tuple(identities), prefix, tuple(fds[:2]), index_view, runtime_guards, cpu=cpu)
    except BaseException as error:
        failures = []
        owned_view, index_view = index_view, None
        owned_fds, fds = tuple(dict.fromkeys(fds)), []
        if owned_view is not None:
            try:
                owned_view.close()
            except BaseException as cleanup_error:
                failures.append(("_observe_resources.index_close", cleanup_error))
        for fd in owned_fds:
            try:
                os.close(fd)
            except BaseException as cleanup_error:
                failures.append(("_observe_resources.close", cleanup_error))
        _finish_cleanup(error, failures)
        raise


def _verify_resources(observed, deadline):
    _index_inventory(observed.index_prefix)
    _require(type(observed.index_view) is _IndexView, "index_identity_mismatch")
    observed.index_view.verify(deadline)
    held = {Path(str(observed.index_prefix) + suffix): identity
            for suffix, _, identity in observed.index_view.members}
    for path, expected, code in observed.identities:
        if path in held:
            _require(expected == held[path] and not path.is_symlink()
                     and _fingerprint(path.lstat()) == expected["fingerprint"], code)
        else:
            actual = _verify_file_identity(path, expected["sha256"], expected["size_bytes"], deadline, code)
            _require(actual == expected, code)
    seals = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
    runtime_fds = {guard.loader_fd for guard in (observed.runtime_guards or {}).values()}
    for fd in (*observed.executable_fds, *runtime_fds):
        _require(fcntl.fcntl(fd, fcntl.F_GET_SEALS) & seals == seals, "executor_identity_mismatch")


def _header_fields(line):
    fields = line.decode("ascii").split("\t")
    result = {}
    for field in fields[1:]:
        _require(len(field) >= 4 and field[2] == ":" and field[:2] not in result,
                 "header_reference_mismatch")
        result[field[:2]] = field[3:]
    return result


def _check_header(lines, contigs, read_group, *, sorted_required, normalized):
    _require(lines and sum(len(line) + 1 for line in lines) <= MAX_HEADER_BYTES,
             "header_reference_mismatch")
    sq, groups, programs, hd = [], [], [], []
    reference = iter(contigs)
    for line in lines:
        kind = line.split(b"\t", 1)[0]
        _require(kind in (b"@HD", b"@SQ", b"@RG", b"@PG"), "header_reference_mismatch")
        values = _header_fields(line)
        if kind == b"@SQ":
            _require(set(values) <= {"SN", "LN", "UR"} and "SN" in values and "LN" in values,
                     "header_reference_mismatch")
            length = _integer(values["LN"].encode(), 1, 2**29 - 1, "header_reference_mismatch")
            _require(next(reference, None) == (values["SN"], length), "header_reference_mismatch")
            sq.append(tuple(sorted(values.items())))
        elif kind == b"@RG":
            groups.append(values)
        elif kind == b"@PG":
            programs.append(values)
        else:
            hd.append(values)
    _require(next(reference, None) is None and groups == [read_group]
             and len(hd) <= 1 and len(programs) == 1, "header_reference_mismatch")
    if hd:
        _require(hd[0].get("VN") == "1.6", "header_reference_mismatch")
    if sorted_required:
        _require(len(hd) == 1 and hd[0].get("SO") == "coordinate", "coordinate_order_mismatch")
    pg = programs[0]
    _require(pg.get("ID") == "bwa-mem2" and pg.get("PN") == "bwa-mem2" and pg.get("VN") == "2.2.1"
             and set(pg) <= ({"ID", "PN", "VN"} if normalized else {"ID", "PN", "VN", "CL"}),
             "header_reference_mismatch")
    return (tuple(sq), tuple(sorted(read_group.items())), ("bwa-mem2", "2.2.1"))


def _integer(raw, lower, upper, code="malformed_output"):
    _require(type(raw) is bytes and 1 <= len(raw) <= 12
             and re.fullmatch(rb"-?[0-9]+", raw), code)
    number = int(raw)
    _require(lower <= number <= upper, code)
    return number


def _sam_lines(stream, file_size, deadline, length_code):
    """Locate line endings in bounded windows, then admit each line without its newline."""
    _require(0 <= file_size <= MAX_SAM_BYTES, "malformed_output")
    fd = stream.fileno()
    page = os.sysconf("SC_PAGE_SIZE")
    offset = start = 0
    while offset < file_size:
        _require(time.monotonic() < deadline, "deadline_exceeded")
        # Leave room for the scanning window and a small line simultaneously.
        available = MAX_PARENT_RSS - _rss()
        window = min(io.DEFAULT_BUFFER_SIZE, file_size - offset,
                     (available // (2 * page)) * page - sys.getsizeof(b""))
        _require(window > 0, "resource_limit_exceeded")
        spare = available - _payload_pages(window)
        chunk = os.pread(fd, window, offset)
        _require(len(chunk) == window, "input_identity_changed")
        pos = 0
        while pos < window:
            end = chunk.find(b"\n", pos)
            if end < 0:
                _require(offset + window - start <= MAX_RECORD_BYTES, length_code)
                break
            size = offset + end - start
            _require(size + 1 <= MAX_RECORD_BYTES, length_code)
            required = _payload_pages(size)
            _require(required <= spare, "resource_limit_exceeded")
            _array_budget(required, deadline)
            if start >= offset:
                yield chunk[start - offset:end]
            else:
                # Only this window and the exact payload coexist, even across many blocks.
                line = os.pread(fd, size, start)
                _require(len(line) == size, "input_identity_changed")
                yield line
                del line
            pos = end + 1
            start = offset + pos
        offset += window
        del chunk
    _require(start == file_size, "malformed_output")


def _iter_sam(path, contigs, read_group, deadline, *, sorted_required=False, normalized=True,
              contig_names=None):
    """Yield one header tuple, then every record; EOF and file identity are checked."""
    if contig_names is None:
        contig_names = {name.encode(): i for i, (name, _) in enumerate(contigs)}
    with _open_read(path, MAX_SAM_BYTES, "malformed_output") as stream:
        before = _fingerprint(os.fstat(stream.fileno()))
        lines = _sam_lines(stream, before[2], deadline, "resource_limit_exceeded")
        header, first = [], None
        while True:
            _remaining(deadline)
            raw = next(lines, None)
            if raw is None:
                break
            _require(b"\r" not in raw and raw.isascii(), "malformed_output")
            if raw.startswith(b"@"):
                header.append(raw)
                _require(sum(len(x) + 1 for x in header) <= MAX_HEADER_BYTES, "resource_limit_exceeded")
            else:
                first = raw
                break
        _check_header(header, contigs, read_group, sorted_required=sorted_required, normalized=normalized)
        yield tuple(header)
        previous = None
        while first is not None:
            _remaining(deadline)
            record = _parse_sam_record(first, contigs, contig_names, deadline=deadline)
            if sorted_required:
                key = (record.rid if record.rid >= 0 else len(contigs), record.pos)
                _require(previous is None or previous <= key, "coordinate_order_mismatch")
                previous = key
            yield record
            raw = next(lines, None)
            if raw is None:
                first = None
            else:
                _require(b"\r" not in raw and raw.isascii()
                         and not raw.startswith(b"@"), "malformed_output")
                first = raw
        _require(before == _fingerprint(os.fstat(stream.fileno()))
                 and before == _fingerprint(Path(path).stat()), "input_identity_changed")


def _normalize_sam_header(source: Path, target: Path, *, contigs, read_group, deadline: float) -> dict:
    """Remove only operational PG command metadata; all record bytes are retained."""
    with _open_read(source, MAX_SAM_BYTES, "malformed_output") as src, target.open("xb") as dst:
        os.chmod(target, 0o600)
        before = _fingerprint(os.fstat(src.fileno()))
        lines = _sam_lines(src, before[2], deadline, "malformed_output")
        header, first = [], None
        while True:
            _remaining(deadline)
            raw = next(lines, None)
            if raw is None:
                break
            _require(b"\r" not in raw and raw.isascii(), "malformed_output")
            if raw.startswith(b"@"):
                header.append(raw)
                _require(sum(len(x) + 1 for x in header) <= MAX_HEADER_BYTES, "resource_limit_exceeded")
            else:
                first = raw
                break
        _check_header(header, contigs, read_group, sorted_required=False, normalized=False)
        normalized = [CANONICAL_PG if line.startswith(b"@PG\t") else line for line in header]
        _require(_check_header(normalized, contigs, read_group, sorted_required=False, normalized=True)
                 == _check_header(header, contigs, read_group, sorted_required=False, normalized=False),
                 "header_reference_mismatch")
        normalized_header = b"\n".join(normalized) + b"\n"
        dst.write(normalized_header)
        expected_content = hashlib.sha256(normalized_header)
        size = sum(len(x) + 1 for x in normalized)
        while first is not None:
            _remaining(deadline)
            _require(not first.startswith(b"@"), "malformed_output")
            size += len(first) + 1
            _require(size <= MAX_SAM_BYTES, "resource_limit_exceeded")
            expected_content.update(first)
            expected_content.update(b"\n")
            dst.write(first)
            dst.write(b"\n")
            raw = next(lines, None)
            if raw is None:
                first = None
            else:
                _require(b"\r" not in raw and raw.isascii(), "malformed_output")
                first = raw
        dst.flush()
        os.fsync(dst.fileno())
        _require(before == _fingerprint(os.fstat(src.fileno()))
                 and before == _fingerprint(source.stat()), "input_identity_changed")
    return _verify_file_identity(target, expected_content.hexdigest(), size, deadline, "input_identity_changed")


def _cigar_ops(raw, deadline=None):
    if raw == b"*":
        return ()
    _require(len(raw) <= MAX_RECORD_BYTES and raw.isascii(), "malformed_output")
    # Count only operation codes. Numeric fields and the accepted ASCII alphabet
    # cannot overlap, so this sizes the list without first expanding any tokens.
    if deadline is not None:
        _remaining(deadline)
    count = sum(raw.count(op) for op in b"MIDNSHP=X")
    _require(count, "malformed_output")
    slots = count * struct.calcsize("P")
    # Account for the exact-sized list, the final tuple, and every operation.
    # On pinned 64-bit CPython each pair and its 28-bit PyLong occupy at most
    # 64 + 32 bytes. The one-character operation strings are cached.
    pair_bytes = 96
    tuple_bytes = sys.getsizeof(()) + slots
    _array_budget(sys.getsizeof([]) + slots + count * pair_bytes + tuple_bytes, deadline)
    operations = [None] * count
    cursor = query_bases = 0
    for i in range(count):
        if i % 256 == 0:
            _array_budget(min(count - i, 256) * pair_bytes, deadline)
        match = _CIGAR.match(raw, cursor)
        _require(match is not None, "malformed_output")
        length = _integer(match[1], 1, 2**28 - 1)
        op = chr(raw[match.end() - 1])
        if op in "MIS=X":
            query_bases += length
            _require(query_bases <= MAX_READ_BASES, "record_out_of_bounds")
        operations[i] = (length, op)
        cursor = match.end()
    _require(cursor == len(raw), "malformed_output")
    _array_budget(tuple_bytes, deadline)
    return tuple(operations)


def _float_bytes(value):
    try:
        return struct.pack("<f", float(value))
    except (ValueError, OverflowError, struct.error):
        raise _Failure("malformed_output") from None


_ARRAY_TYPES = {"c": ("<b", -(2**7), 2**7 - 1), "C": ("<B", 0, 2**8 - 1),
                "s": ("<h", -(2**15), 2**15 - 1), "S": ("<H", 0, 2**16 - 1),
                "i": ("<i", -(2**31), 2**31 - 1), "I": ("<I", 0, 2**32 - 1)}


def _array_budget(size, deadline):
    if deadline is not None:
        _require(time.monotonic() < deadline, "deadline_exceeded")
    _require(size <= MAX_PARENT_RSS - _rss(), "resource_limit_exceeded")


def _sam_array(raw, deadline):
    # Keep packed elements instead of simultaneously retaining split text and Python objects.
    subtype = raw[5:6].decode("ascii")
    _require(subtype in _ARRAY_TYPES or subtype == "f", "malformed_output")
    _require(len(raw) == 6 or raw[6:7] == b",", "malformed_output")
    count = raw.count(b",", 6)
    fmt = "<f" if subtype == "f" else _ARRAY_TYPES[subtype][0]
    width = struct.calcsize(fmt)
    _array_budget(count * width, deadline)
    packed = bytearray(count * width)
    start = 7
    for i in range(count):
        if i and i % 1024 == 0:
            _array_budget(0, deadline)
        end = raw.find(b",", start)
        if end < 0:
            end = len(raw)
        if subtype == "f":
            # A long decimal needs scratch space for the token and its conversion.
            if end - start > 128:
                _array_budget(2 * (end - start) + 1, deadline)
            packed[i * width:(i + 1) * width] = _float_bytes(raw[start:end])
        else:
            _require(end - start <= 12, "malformed_output")
            _, lower, upper = _ARRAY_TYPES[subtype]
            struct.pack_into(fmt, packed, i * width, _integer(raw[start:end], lower, upper))
        start = end + 1
    _array_budget(len(packed), deadline)
    return subtype, bytes(packed)


def _sam_tags(parts, deadline=None):
    tags, seen = [], set()
    for raw in parts:
        _require(len(raw) >= 5 and raw[2:3] == raw[4:5] == b":", "malformed_output")
        tag, kind = raw[:2].decode("ascii"), raw[3:4].decode("ascii")
        _require(_TAG.fullmatch(tag) and tag not in seen, "malformed_output")
        seen.add(tag)
        if kind == "B":
            tags.append((tag, kind, _sam_array(raw, deadline)))
            continue
        data = raw[5:].decode("ascii")
        if kind == "i":
            value = _integer(data.encode(), -(2**31), 2**32 - 1)
        elif kind == "f":
            _require(len(data) <= 128, "malformed_output")
            value = _float_bytes(data)
        elif kind == "A":
            _require(len(data) == 1 and 33 <= ord(data) <= 126, "malformed_output")
            value = data
        elif kind == "Z":
            _require(all(32 <= ord(ch) <= 126 for ch in data), "malformed_output")
            value = data
        elif kind == "H":
            _require(len(data) % 2 == 0 and re.fullmatch("[0-9A-F]*", data), "malformed_output")
            value = data
        else:
            raise _Failure("malformed_output")
        tags.append((tag, kind, value))
    # Sorting in place retains one pointer vector; reserve scratch and the final tuple.
    _array_budget(sys.getsizeof(()) + len(tags) * struct.calcsize("P"), deadline)
    tags.sort()
    return tuple(tags)


@dataclass(frozen=True, slots=True)
class _Record:
    qname: bytes
    flag: int
    rid: int
    pos: int
    mapq: int
    cigar: tuple
    next_rid: int
    next_pos: int
    tlen: int
    sequence: bytes | None
    quality: bytes | None
    tags: tuple


def _check_record(record, contigs):
    r = record
    _require(0 < len(r.qname) <= 254 and all(33 <= x <= 126 and x != 64 for x in r.qname),
             "malformed_output")
    _require(0 <= r.flag <= 65535 and r.flag & 1
             and bool(r.flag & 64) != bool(r.flag & 128), "malformed_output")
    _require(-1 <= r.rid < len(contigs) and -1 <= r.next_rid < len(contigs)
             and r.pos >= -1 and r.next_pos >= -1, "record_out_of_bounds")
    _require(0 <= r.mapq <= 255 and -(2**31) <= r.tlen < 2**31, "malformed_output")
    if r.sequence is not None:
        _require(0 < len(r.sequence) <= MAX_READ_BASES
                 and set(r.sequence) <= set(b"=ACMGRSVTWYHKDBN"), "record_out_of_bounds")
    if r.quality is not None:
        _require(r.sequence is not None and len(r.quality) == len(r.sequence)
                 and all(33 <= x <= 126 for x in r.quality), "malformed_output")
    query = sum(n for n, op in r.cigar if op in "MIS=X")
    width = sum(n for n, op in r.cigar if op in "MDN=X")
    if r.cigar and r.sequence is not None:
        _require(query == len(r.sequence), "record_out_of_bounds")
    for i, (_, op) in enumerate(r.cigar):
        if op == "H":
            _require(i in (0, len(r.cigar) - 1), "malformed_output")
        if op == "S":
            _require(all(r.cigar[j][1] == "H" for j in range(i))
                     or all(r.cigar[j][1] == "H" for j in range(i + 1, len(r.cigar))),
                     "malformed_output")
    if r.rid < 0:
        _require(r.pos == -1 and r.flag & 4, "record_out_of_bounds")
    else:
        _require(0 <= r.pos < contigs[r.rid][1], "record_out_of_bounds")
    if r.next_rid < 0:
        _require(r.next_pos == -1, "record_out_of_bounds")
    else:
        _require(0 <= r.next_pos < contigs[r.next_rid][1], "record_out_of_bounds")
    if not r.flag & 4:
        _require(r.rid >= 0 and r.cigar and r.pos + max(width, 1) <= contigs[r.rid][1],
                 "record_out_of_bounds")
    return r


def _sam_optional_fields(line, separator, deadline):
    if separator < 0:
        return
    count = line.count(b"\t", separator)
    # A valid SAM record cannot use any two-character tag more than once.
    _require(count <= 52 * 62, "malformed_output")
    # Keep headroom for the seen set (including growth), tag tuples, keys,
    # list growth and fixed value headers alongside each variable field.
    collection_bytes = 512 * count
    while separator >= 0:
        start = separator + 1
        separator = line.find(b"\t", start)
        end = len(line) if separator < 0 else separator
        size = end - start
        _require(size >= 5, "malformed_output")
        # The field slice, its value slice and ASCII conversion can coexist.
        _array_budget(collection_bytes + 3 * size, deadline)
        yield line[start:end]


def _parse_sam_record(line, contigs, contig_names, deadline=None):
    start = 0
    for _ in range(10):
        end = line.find(b"\t", start)
        _require(end >= 0, "malformed_output")
        start = end + 1
    optional = line.find(b"\t", start)
    end = len(line) if optional < 0 else optional
    # The eleven mandatory fields have fixed cardinality. Account for a prefix
    # and its field copies without ever splitting or copying the optional tail.
    _array_budget(2 * end + 1024, deadline)
    fields = line[:end].split(b"\t", 10)
    rid = -1 if fields[2] == b"*" else contig_names.get(fields[2], -2)
    next_rid = rid if fields[6] == b"=" else (-1 if fields[6] == b"*" else contig_names.get(fields[6], -2))
    record = _Record(
        fields[0], _integer(fields[1], 0, 65535), rid,
        _integer(fields[3], 0, 2**31 - 1, "record_out_of_bounds") - 1,
        _integer(fields[4], 0, 255), _cigar_ops(fields[5], deadline=deadline), next_rid,
        _integer(fields[7], 0, 2**31 - 1, "record_out_of_bounds") - 1,
        _integer(fields[8], -(2**31), 2**31 - 1),
        None if fields[9] == b"*" else fields[9].upper(),
        None if fields[10] == b"*" else fields[10],
        _sam_tags(_sam_optional_fields(line, optional, deadline), deadline),
    )
    return _check_record(record, contigs)


# A JSON string chunk can use six ASCII escapes per character. Reserve bounded
# temporary copies, the small record fields and the fixed-depth encoder as well.
_RECORD_JSON_CHARS = 256
_RECORD_HASH_SCRATCH = 4 * 6 * _RECORD_JSON_CHARS + 8192


def _emit_record_json(digest, value, deadline):
    if value is None:
        digest.update(b"null")
    elif isinstance(value, int):
        digest.update(str(value).encode("ascii"))
    elif isinstance(value, str):
        if len(value) <= _RECORD_JSON_CHARS:
            digest.update(json.encoder.encode_basestring_ascii(value).encode("ascii"))
            return
        digest.update(b'"')
        for offset in range(0, len(value), _RECORD_JSON_CHARS):
            if offset % (64 * _RECORD_JSON_CHARS) == 0:
                _array_budget(_RECORD_HASH_SCRATCH, deadline)
            # Escaping is per character; keep one pair of enclosing quotes.
            quoted = json.encoder.encode_basestring_ascii(value[offset:offset + _RECORD_JSON_CHARS])
            digest.update(quoted[1:-1].encode("ascii"))
        digest.update(b'"')
    else:
        digest.update(b"[")
        for index, member in enumerate(value):
            if index:
                digest.update(b",")
                if index % 256 == 0:
                    _array_budget(_RECORD_HASH_SCRATCH, deadline)
            _emit_record_json(digest, member, deadline)
        digest.update(b"]")


def _record_hash(r, *, deadline=None, readback_deadline=None):
    if deadline is None:
        deadline = readback_deadline
    _array_budget(_RECORD_HASH_SCRATCH, deadline)
    digest = hashlib.sha256()

    def projected_tags():
        # Only a SAM readback loses precision in the pinned HTSlib %g formatter.
        for tag, kind, value in r.tags:
            if kind == "f":
                if readback_deadline is not None:
                    value = _float_bytes(format(struct.unpack("<f", value)[0], ".6g"))
                value = value.hex()
            elif kind == "B":
                subtype, packed = value
                if subtype == "f" and readback_deadline is not None:
                    packed_hash = hashlib.sha256()
                    for i, (number,) in enumerate(struct.iter_unpack("<f", packed)):
                        if i % 1024 == 0:
                            _remaining(readback_deadline)
                        packed_hash.update(_float_bytes(format(number, ".6g")))
                    value = (subtype, packed_hash.hexdigest())
                else:
                    value = (subtype, _sha(packed))
            yield tag, kind, value

    fields = (r.qname.decode("ascii"), r.flag, r.rid, r.pos, r.mapq, r.cigar,
              r.next_rid, r.next_pos, r.tlen,
              None if r.sequence is None else r.sequence.decode("ascii"),
              None if r.quality is None else r.quality.decode("ascii"), projected_tags())
    _emit_record_json(digest, fields, deadline)
    return digest.digest()


class _BinaryReader:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def take(self, n):
        _require(type(n) is int and 0 <= n <= len(self.data) - self.pos, "truncated_output")
        value = self.data[self.pos:self.pos + n]
        self.pos += n
        return value

    def unpack(self, fmt):
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))

    def u32(self):
        return self.unpack("<I")[0]

    def u64(self):
        return self.unpack("<Q")[0]


class _BgzfReader:
    """One physical block at a time; retain only block offset metadata."""
    def __init__(self, path, deadline):
        self.path, self.deadline = Path(path), deadline
        self.stream = _open_read(path, MAX_BAM_BYTES, "malformed_output")
        try:
            self.identity = _fingerprint(os.fstat(self.stream.fileno()))
            self.buffer = b""
            self.buffer_pos = 0
            self.pos = self.decoded = self.compressed = 0
            self.blocks = {}
            self.eof = False
        except BaseException as error:
            stream, self.stream = self.stream, None
            try:
                stream.close()
            except BaseException as cleanup_error:
                try:
                    notes = getattr(error, "__notes__", [])
                    if type(notes) is list and len(notes) < 8:
                        error.add_note("_BgzfReader.init_close: " + type(cleanup_error).__name__[:64])
                except BaseException:
                    pass
            raise

    def _block(self):
        _remaining(self.deadline)
        if self.eof:
            return False
        # Compressed input, decoded output, inflater state and temporary copies
        # can coexist with the previous block and accumulated record pieces.
        _array_budget(4 * 65536, self.deadline)
        offset = self.compressed
        fixed = self.stream.read(12)
        _require(len(fixed) == 12, "truncated_output")
        _require(fixed[:4] == b"\x1f\x8b\x08\x04", "malformed_output")
        xlen = struct.unpack_from("<H", fixed, 10)[0]
        _require(6 <= xlen <= 65506, "malformed_output")
        extra = self.stream.read(xlen)
        _require(len(extra) == xlen, "truncated_output")
        j, sizes = 0, []
        while j < len(extra):
            _require(j + 4 <= len(extra), "truncated_output")
            tag = extra[j:j + 2]
            size = struct.unpack_from("<H", extra, j + 2)[0]
            j += 4
            _require(j + size <= len(extra), "truncated_output")
            if tag == b"BC":
                _require(size == 2, "malformed_output")
                sizes.append(struct.unpack_from("<H", extra, j)[0] + 1)
            j += size
        _require(len(sizes) == 1 and 12 + xlen + 8 <= sizes[0] <= 65536, "malformed_output")
        size = sizes[0]
        _require(offset + size <= self.identity[2], "truncated_output")
        tail = self.stream.read(size - 12 - xlen)
        _require(len(tail) == size - 12 - xlen, "truncated_output")
        # Output blocks and final bytes can coexist with the compressed slice
        # and a retained unused/unconsumed-input copy. Admit both pairs and state.
        _array_budget(2 * _payload_pages(65537) + 2 * _payload_pages(len(tail) - 8)
                      + 65536, self.deadline)
        inflater = zlib.decompressobj(-15)
        try:
            data = inflater.decompress(tail[:-8], 65537)
        except zlib.error:
            raise _Failure("output_checksum_error") from None
        _require(inflater.eof and not inflater.unused_data and not inflater.unconsumed_tail
                 and len(data) <= 65536, "output_checksum_error")
        crc, isize = struct.unpack("<II", tail[-8:])
        _require(isize == len(data) and crc == zlib.crc32(data) & 0xffffffff, "output_checksum_error")
        # Admit a replacement table while the old table and decoded block stay
        # live. The owned integer-key map only grows; four times its current
        # reported size covers the next CPython table, including an index-width step.
        metadata_bytes = sys.getsizeof((0, 0)) + 4 * sys.getsizeof(MAX_DECODED_BYTES)
        _array_budget(_payload_pages(4 * sys.getsizeof(self.blocks))
                      + _payload_pages(metadata_bytes), self.deadline)
        self.blocks[offset] = (self.decoded, len(data))
        self.compressed += size
        self.decoded += len(data)
        _require(self.decoded <= MAX_DECODED_BYTES, "resource_limit_exceeded")
        self.buffer, self.buffer_pos = data, 0
        if size == len(BGZF_EOF) and fixed + extra + tail == BGZF_EOF:
            _require(self.compressed == self.identity[2], "malformed_output")
            self.eof = True
        elif self.compressed == self.identity[2]:
            raise _Failure("truncated_output")
        return True

    def read(self, n, *, at_eof=False):
        _require(0 <= n <= MAX_RECORD_BYTES, "resource_limit_exceeded")
        parts, remaining = [], n
        while remaining:
            if self.buffer_pos == len(self.buffer):
                if not self._block():
                    break
                if not self.buffer and self.eof:
                    break
                continue
            count = min(remaining, len(self.buffer) - self.buffer_pos)
            # Reserve the slice and a replacement parts-list allocation before
            # either allocation; earlier pieces remain live until the final join.
            list_growth = sys.getsizeof(parts) + 2 * (len(parts) + 1) * struct.calcsize("@P")
            _array_budget(_payload_pages(count) + _payload_pages(list_growth), self.deadline)
            parts.append(self.buffer[self.buffer_pos:self.buffer_pos + count])
            self.buffer_pos += count
            self.pos += count
            remaining -= count
        _require(remaining == 0 or at_eof and remaining == n and self.eof, "truncated_output")
        if len(parts) > 1:
            # The decoded pieces are still resident. CPython's bytes.join also
            # allocates a Py_buffer table when its ten stack entries are full.
            page = os.sysconf("SC_PAGE_SIZE")
            result_size = sys.getsizeof(b"") + n
            needed = ((result_size + page - 1) // page) * page
            if len(parts) > 10:
                table_size = len(parts) * struct.calcsize("@2P2n2i5P")
                needed += ((table_size + page - 1) // page) * page
            _array_budget(needed, self.deadline)
        return b"".join(parts)

    def finish(self):
        _require(self.eof and self.compressed == self.identity[2]
                 and self.pos == self.decoded and self.buffer_pos == len(self.buffer), "truncated_output")
        _require(self.identity == _fingerprint(os.fstat(self.stream.fileno()))
                 and self.identity == _fingerprint(self.path.stat()), "input_identity_changed")

    def close(self):
        self.stream.close()


def _bam_tags(raw, deadline=None, *, start=0):
    r, tags, seen = _BinaryReader(raw), [], set()
    r.pos = start
    while r.pos < len(raw):
        tag, kind = r.take(2).decode("ascii"), r.take(1).decode("ascii")
        _require(_TAG.fullmatch(tag) and tag not in seen, "malformed_output")
        seen.add(tag)
        if kind in _ARRAY_TYPES:
            value = r.unpack(_ARRAY_TYPES[kind][0])[0]
            kind = "i"
        elif kind == "f":
            value = r.take(4)
        elif kind == "A":
            value = r.take(1).decode("ascii")
            _require(33 <= ord(value) <= 126, "malformed_output")
        elif kind in ("Z", "H"):
            end = raw.find(b"\0", r.pos)
            _require(end >= r.pos, "truncated_output")
            length = end - r.pos
            # The sliced bytes stay live until the compact ASCII string exists.
            _array_budget(_payload_pages(length) + _payload_pages(length, sys.getsizeof("")), deadline)
            value = r.take(length).decode("ascii")
            r.take(1)
            if kind == "Z":
                _require(all(32 <= ord(ch) <= 126 for ch in value), "malformed_output")
            else:
                _require(len(value) % 2 == 0 and re.fullmatch("[0-9A-F]*", value), "malformed_output")
        elif kind == "B":
            subtype, count = r.take(1).decode("ascii"), r.u32()
            _require(subtype in _ARRAY_TYPES or subtype == "f", "malformed_output")
            fmt = "<f" if subtype == "f" else _ARRAY_TYPES[subtype][0]
            size = struct.calcsize(fmt)
            _require(count <= (len(raw) - r.pos) // size, "truncated_output")
            _array_budget(count * size, deadline)
            value = (subtype, r.take(count * size))
        else:
            raise _Failure("malformed_output")
        tags.append((tag, kind, value))
    return tuple(sorted(tags))


def _bam_header(reader, contigs, read_group):
    _require(reader.read(4) == b"BAM\x01", "malformed_output")
    n = struct.unpack("<I", reader.read(4))[0]
    _require(n <= MAX_HEADER_BYTES, "resource_limit_exceeded")
    text = reader.read(n).rstrip(b"\0")
    _require(text.endswith(b"\n") and b"\0" not in text and b"\r" not in text and text.isascii(),
             "malformed_output")
    header = tuple(text.splitlines())
    _check_header(header, contigs, read_group, sorted_required=True, normalized=True)
    nref = struct.unpack("<I", reader.read(4))[0]
    _require(nref == len(contigs), "header_reference_mismatch")
    refs = []
    for _ in range(nref):
        size = struct.unpack("<I", reader.read(4))[0]
        _require(2 <= size <= 1024, "malformed_output")
        name = reader.read(size)
        _require(name[-1:] == b"\0" and b"\0" not in name[:-1], "malformed_output")
        length = struct.unpack("<I", reader.read(4))[0]
        refs.append((name[:-1].decode("ascii"), length))
    _require(tuple(refs) == tuple(contigs), "header_reference_mismatch")
    return header


def _reg2bin(begin, end):
    end -= 1
    for shift, offset in ((14, 4681), (17, 585), (20, 73), (23, 9), (26, 1)):
        if begin >> shift == end >> shift:
            return offset + (begin >> shift)
    return 0


def _containing_bins(begin, end):
    """Canonical record bin and containing ancestors, including HTSlib promotion."""
    end -= 1
    values = {0}
    for shift, offset in ((14, 4681), (17, 585), (20, 73), (23, 9), (26, 1)):
        if begin >> shift == end >> shift:
            values.add(offset + (begin >> shift))
    return values


def _bam_record(reader, contigs, *, deadline=None):
    start = reader.pos
    length_bytes = reader.read(4, at_eof=True)
    if not length_bytes:
        return None
    size = struct.unpack("<I", length_bytes)[0]
    _require(32 <= size <= MAX_RECORD_BYTES, "malformed_output")
    block = _BinaryReader(reader.read(size))
    rid, pos, lname, mapq, bin_id, ncigar, flag, lseq, nrid, npos, tlen = block.unpack("<iiBBHHHiiii")
    _require(1 <= lname <= 255 and 0 <= lseq <= MAX_READ_BASES, "record_out_of_bounds")
    name = block.take(lname)
    _require(name.endswith(b"\0") and b"\0" not in name[:-1], "malformed_output")
    _require(ncigar <= (len(block.data) - block.pos) // 4, "truncated_output")
    # Use the long-CIGAR per-operation allowance for decoded pairs, list
    # growth and tuple slots, including fixed headers and RSS page rounding.
    _array_budget(_payload_pages(ncigar * 128, sys.getsizeof([]) + sys.getsizeof(())), deadline)
    operations = []
    for i in range(ncigar):
        if i and i % 1024 == 0:
            _array_budget(0, deadline)
        value = block.u32()
        _require((value & 15) <= 8 and value >> 4 > 0, "malformed_output")
        operations.append((value >> 4, "MIDNSHP=X"[value & 15]))
    packed = block.take((lseq + 1) // 2)
    sequence = bytes(b"=ACMGRSVTWYHKDBN"[(packed[i // 2] >> (4 if i % 2 == 0 else 0)) & 15]
                     for i in range(lseq)) if lseq else None
    qualities = block.take(lseq)
    if not qualities or all(q == 255 for q in qualities):
        quality = None
    else:
        _require(all(q <= 93 for q in qualities), "malformed_output")
        quality = bytes(q + 33 for q in qualities)
    tags = _bam_tags(block.data, deadline, start=block.pos)
    cg = next((value for tag, kind, value in tags if tag == "CG" and kind == "B"), None)
    if cg is not None and len(operations) == 2 and operations[0] == (lseq, "S") and operations[1][1] == "N":
        _require(cg[0] == "I" and len(cg[1]) // 4 > 65535, "malformed_output")
        # Account for the decoded (length, op) pairs and both list and tuple slots.
        _array_budget((len(cg[1]) // 4) * 128, deadline)
        placeholder_span = operations[1][0]
        operations = []
        for i, (value,) in enumerate(struct.iter_unpack("<I", cg[1])):
            if i and i % 1024 == 0:
                _array_budget(0, deadline)
            _require((value & 15) <= 8 and value >> 4 > 0, "malformed_output")
            operations.append((value >> 4, "MIDNSHP=X"[value & 15]))
        _require(sum(n for n, op in operations if op in "MDN=X") == placeholder_span
                 and sum(n for n, op in operations if op in "MIS=X") == lseq, "record_out_of_bounds")
        tags = tuple(item for item in tags if item[0] != "CG")
    _array_budget(_payload_pages(len(operations) * struct.calcsize("P"), sys.getsizeof(())), deadline)
    record = _check_record(_Record(name[:-1], flag, rid, pos, mapq, tuple(operations),
                                  nrid, npos, tlen, sequence, quality, tags), contigs)
    width = sum(n for n, op in record.cigar if op in "MDN=X") if not flag & 4 else 0
    width = max(1, width)
    _require(bin_id == _reg2bin(pos, pos + width), "malformed_output")
    return record, (start, reader.pos, rid, pos, width, flag, bin_id)


def _primary_link(record):
    own = (record.rid, record.pos, bool(record.flag & 16), bool(record.flag & 4))
    other = (record.next_rid, record.next_pos, bool(record.flag & 32), bool(record.flag & 8))
    if own[3]:
        own = (own[0], own[1], None, True)
    if other[3]:
        other = (other[0], other[1], None, True)
    if record.flag & 64:
        return record.qname, own, other, bool(record.flag & 2), record.tlen
    return record.qname, other, own, bool(record.flag & 2), -record.tlen


def _source_sam_proof(snapshot, records, *, deadline=None, readback_deadline=None):
    """Bind native read blocks to exact input occurrences, retaining all multiplicities."""
    semantic, projected, recoveries = Counter(), Counter(), Counter()
    ordinal, last_mate, primary_seen, first_link = -1, None, False, None
    complement = bytes.maketrans(b"ACGTN", b"TGCAN")
    for record in records:
        mate = 1 if record.flag & 64 else 2
        if mate != last_mate:
            _require(ordinal < 0 or primary_seen, "primary_accounting_mismatch")
            ordinal += 1
            _require(ordinal < len(snapshot.ordered_reads), "primary_accounting_mismatch")
            last_mate, primary_seen = mate, False
        qname, expected_mate, original_seq, original_qual = snapshot.ordered_reads[ordinal]
        _require((record.qname, mate) == (qname, expected_mate), "primary_accounting_mismatch")
        nonprimary = bool(record.flag & (256 | 2048))
        code = "secondary_supplementary_accounting_mismatch" if nonprimary else "primary_accounting_mismatch"
        left = record.cigar[0][0] if record.cigar and record.cigar[0][1] == "H" else 0
        right = record.cigar[-1][0] if record.cigar and record.cigar[-1][1] == "H" else 0
        if nonprimary:
            query = sum(n for n, op in record.cigar if op in "MIS=X")
            _require(query + left + right == len(original_seq), code)
        else:
            _require(not any(op == "H" for _, op in record.cigar), code)
        if record.flag & 16:
            original_seq = original_seq.translate(complement)[::-1]
            original_qual = original_qual[::-1]
        stop = len(original_seq) - right
        expected_seq, expected_qual = original_seq[left:stop], original_qual[left:stop]
        _require(record.sequence is None or record.sequence == expected_seq, code)
        _require(record.quality is None or record.quality == expected_qual, code)
        projected_key = _record_hash(record, deadline=deadline)
        view_key = (projected_key if readback_deadline is None
                    else _record_hash(record, readback_deadline=readback_deadline))
        projected[view_key] += 1
        # A secondary record may intentionally omit both fields. Never fill it.
        if (not record.flag & 256 and record.quality is None
                and record.sequence is not None and len(record.sequence) == 1
                and expected_qual == b"*"):
            recoveries[projected_key] += 1
            record = replace(record, quality=b"*")
        if not record.flag & 256:
            _require(record.sequence == expected_seq and record.quality == expected_qual, code)
        if not nonprimary:
            _require(not primary_seen and record.sequence == expected_seq
                     and record.quality == expected_qual, code)
            primary_seen = True
            link = _primary_link(record)
            if mate == 1:
                _require(first_link is None, code)
                first_link = link
            else:
                _require(first_link is not None and first_link == link, code)
                first_link = None
        semantic[_record_hash(record, deadline=deadline)] += 1
    _require(ordinal + 1 == len(snapshot.ordered_reads) and primary_seen
             and first_link is None, "primary_accounting_mismatch")
    return semantic, projected, recoveries


def _consume_record(counter, key, code):
    _require(counter[key] > 0, code)
    counter[key] -= 1
    if not counter[key]:
        del counter[key]


class _CapturedBamReader:
    """Capture only one bounded BAM header or record while using the physical reader."""
    def __init__(self, reader):
        self.reader, self.data = reader, bytearray()

    @property
    def pos(self):
        return self.reader.pos

    def read(self, n, *, at_eof=False):
        _require(n <= MAX_RECORD_BYTES + 4 - len(self.data), "resource_limit_exceeded")
        value = self.reader.read(n, at_eof=at_eof)
        size = len(self.data) + len(value)
        allocated = self.data.__alloc__()
        if value and size >= allocated:
            # CPython includes a terminator on major growth and overallocates
            # on moderate growth. The old backing buffer can still be resident.
            capacity = size + 1
            if size * 8 <= allocated * 9:
                capacity = size + (size >> 3) + (3 if size < 9 else 6)
            _array_budget(_payload_pages(capacity), self.reader.deadline)
        self.data += value
        return value

    def take(self):
        # Transfer exclusive ownership for output or the single-byte repair.
        value, self.data = self.data, bytearray()
        return value


class _BoundedBgzfWriter:
    """Fixed-header BGZF output with bounded chunks, physical size and owned workspace."""
    def __init__(self, stream, workspace, deadline):
        self.stream, self.workspace, self.deadline = stream, workspace, deadline
        self.buffer, self.decoded, self.compressed = bytearray(), 0, 0
        self.digest = hashlib.sha256()

    def _physical(self, value):
        _remaining(self.deadline)
        _require(self.compressed + len(value) <= MAX_BAM_BYTES, "resource_limit_exceeded")
        _require(shutil.disk_usage(self.workspace).free - len(value) >= MIN_FREE_BYTES,
                 "resource_unavailable")
        self.stream.write(value)
        self.digest.update(value)
        self.compressed += len(value)
        self.stream.flush()
        _require(shutil.disk_usage(self.workspace).free >= MIN_FREE_BYTES, "resource_unavailable")
        _require(_owned_size(self.workspace) <= MAX_MUTABLE_BYTES, "resource_limit_exceeded")

    def _block(self, value):
        compressor = zlib.compressobj(level=6, wbits=-15)
        payload = compressor.compress(value) + compressor.flush()
        total = 18 + len(payload) + 8
        _require(total <= 65536, "resource_limit_exceeded")
        prefix = b"\x1f\x8b\x08\x04" + b"\0" * 4 + b"\0\xff" + struct.pack("<H", 6)
        prefix += b"BC" + struct.pack("<HH", 2, total - 1)
        self._physical(prefix + payload + struct.pack("<II", zlib.crc32(value) & 0xffffffff, len(value)))

    def write(self, value):
        self.decoded += len(value)
        _require(self.decoded <= MAX_DECODED_BYTES, "resource_limit_exceeded")
        offset = 0
        while offset < len(value):
            count = min(32768 - len(self.buffer), len(value) - offset)
            self.buffer.extend(value[offset:offset + count])
            offset += count
            if len(self.buffer) == 32768:
                self._block(bytes(self.buffer))
                self.buffer.clear()

    def finish(self):
        if self.buffer:
            self._block(bytes(self.buffer))
            self.buffer.clear()
        self._physical(BGZF_EOF)
        os.fsync(self.stream.fileno())


def _restore_sam_quality_sentinels(snapshot, *, contigs, read_group, sam_path, bam_path, deadline):
    """Recover only source-proven solitary Phred9 values lost by SAM-to-BAM conversion."""
    _verify_snapshot(snapshot, deadline)
    source = _iter_sam(sam_path, contigs, read_group, deadline)
    with _owned_context(closing(source), "quality.source_close"):
        source_header = next(source)
        semantic, projected, recoveries = _source_sam_proof(snapshot, source, deadline=deadline)
    if not recoveries:
        return
    temporary = Path(bam_path).with_name("alignment-quality.tmp.bam")
    physical = _BgzfReader(bam_path, deadline)
    captured = _CapturedBamReader(physical)
    created = False
    initiating_failure = None
    try:
        with _owned_context(temporary.open("xb"), "quality.output_close") as output:
            created = True
            os.chmod(temporary, 0o600)
            writer = _BoundedBgzfWriter(output, temporary.parent, deadline)
            header = _bam_header(captured, contigs, read_group)
            _require(_check_header(source_header, contigs, read_group,
                                   sorted_required=False, normalized=True)
                     == _check_header(header, contigs, read_group,
                                      sorted_required=True, normalized=True),
                     "header_reference_mismatch")
            writer.write(captured.take())
            previous = None
            while True:
                _remaining(deadline)
                item = _bam_record(captured, contigs, deadline=deadline)
                if item is None:
                    break
                record, _ = item
                raw = captured.take()
                key = _record_hash(record, deadline=deadline)
                _consume_record(projected, key, "primary_accounting_mismatch")
                if recoveries[key]:
                    _require(record.sequence is not None and len(record.sequence) == 1
                             and record.quality is None and not record.flag & 256,
                             "primary_accounting_mismatch")
                    name_length = raw[12]
                    cigar_count = struct.unpack_from("<H", raw, 16)[0]
                    sequence_length = struct.unpack_from("<i", raw, 20)[0]
                    quality_offset = 36 + name_length + 4 * cigar_count + (sequence_length + 1) // 2
                    _require(sequence_length == 1 and raw[quality_offset] == 255, "malformed_output")
                    raw[quality_offset] = 9
                    record = replace(record, quality=b"*")
                    _consume_record(recoveries, key, "primary_accounting_mismatch")
                _consume_record(semantic, _record_hash(record, deadline=deadline), "primary_accounting_mismatch")
                coordinate = (record.rid if record.rid >= 0 else len(contigs), record.pos)
                _require(previous is None or previous <= coordinate, "coordinate_order_mismatch")
                previous = coordinate
                writer.write(raw)
            physical.finish()
            _require(not semantic and not projected and not recoveries, "primary_accounting_mismatch")
            writer.finish()
        _verify_file_identity(temporary, writer.digest.hexdigest(), writer.compressed,
                              deadline, "input_identity_changed")
        _verify_snapshot(snapshot, deadline)
        os.replace(temporary, bam_path)
    except BaseException as error:
        initiating_failure = error
        raise
    finally:
        cleanup_failures = []
        try:
            physical.close()
        except BaseException as cleanup_error:
            cleanup_failures.append(("physical_close", cleanup_error))
        if created:
            try:
                temporary.unlink(missing_ok=True)
            except BaseException as cleanup_error:
                cleanup_failures.append(("temporary_unlink", cleanup_error))
        if cleanup_failures and initiating_failure is not None:
            cleanup_details = [
                {
                    "stage": stage,
                    "exception_type": type(error).__name__,
                    "errno": error.errno if isinstance(error, OSError) else None,
                }
                for stage, error in cleanup_failures
            ]
            cleanup_receipt = {
                "status": "FAIL",
                "operation": "restore_sam_quality_sentinels",
                "initiating_exception_type": type(initiating_failure).__name__,
                "initiating_diagnostic": (
                    initiating_failure.code if isinstance(initiating_failure, _Failure) else None),
                "cleanup_failure": cleanup_details[0],
                "temporary_name": temporary.name,
            }
            if len(cleanup_details) > 1:
                cleanup_receipt["additional_cleanup_failures"] = cleanup_details[1:]
            try:
                if _refusal_budget_available(deadline):
                    _private_json(temporary.with_name("alignment-quality.cleanup.json"),
                                  cleanup_receipt, deadline=deadline)
            except BaseException as error:
                cleanup_failures.append(("cleanup_receipt", error))
        _finish_cleanup(initiating_failure, cleanup_failures)


class _Accounting:
    def __init__(self, snapshot, read_group, source_records):
        self.snapshot, self.read_group = snapshot, read_group
        self.source_records = source_records
        self.primary = Counter()
        self.mate_first, self.mate_second = Counter(), Counter()
        self.counts = dict(pairs=snapshot.pair_count, records=0, primary=0, primary_mapped=0,
                           primary_unmapped=0, secondary=0, supplementary=0,
                           secondary_and_supplementary=0, nonprimary_union=0, no_coordinate=0,
                           orientation_restored_multiplicity_equal_FASTQ=False)

    def add(self, r, deadline=None):
        record_key = _record_hash(r, deadline=deadline)
        c = self.counts
        c["records"] += 1
        c["no_coordinate"] += int(r.rid < 0)
        mate = 1 if r.flag & 64 else 2
        key = (r.qname, mate)
        _require(key in self.snapshot.source_reads, "primary_accounting_mismatch")
        _require(("RG", "Z", self.read_group["ID"]) in r.tags, "header_reference_mismatch")
        secondary, supplementary = bool(r.flag & 256), bool(r.flag & 2048)
        c["secondary"] += int(secondary)
        c["supplementary"] += int(supplementary)
        c["secondary_and_supplementary"] += int(secondary and supplementary)
        reverse = bool(r.flag & 16)
        seq = r.sequence.translate(_COMPLEMENT)[::-1] if reverse and r.sequence is not None else r.sequence
        qual = r.quality[::-1] if reverse and r.quality is not None else r.quality
        if secondary or supplementary:
            c["nonprimary_union"] += 1
            # Native SAM already proves the complete semantic record against its
            # exact source occurrence, including clipping and quality recovery.
            _require(self.source_records.get(record_key, 0) > 0,
                     "secondary_supplementary_accounting_mismatch")
            return record_key
        c["primary"] += 1
        c["primary_unmapped" if r.flag & 4 else "primary_mapped"] += 1
        _require(seq is not None and qual is not None
                 and not any(op == "H" for _, op in r.cigar), "primary_accounting_mismatch")
        self.primary[(r.qname, mate, seq, qual)] += 1
        # An occurrence multiset, rather than a QNAME dictionary, retains aliases.
        token = _primary_link(r)
        if mate == 1:
            self.mate_first[token] += 1
        else:
            self.mate_second[token] += 1
        return record_key

    def finish(self):
        c = self.counts
        _require(self.primary == self.snapshot.expected_reads
                 and c["primary"] == self.snapshot.pair_count * 2,
                 "primary_accounting_mismatch")
        _require(self.mate_first == self.mate_second, "primary_accounting_mismatch")
        _require(c["primary"] + c["nonprimary_union"] == c["records"]
                 and c["nonprimary_union"] == c["secondary"] + c["supplementary"] - c["secondary_and_supplementary"],
                 "secondary_supplementary_accounting_mismatch")
        c["orientation_restored_multiplicity_equal_FASTQ"] = True
        return c


def _bai_record_covered(bins, item):
    """Check one record using only its candidate bins."""
    start, end, _, pos, width, _, _ = item
    matching = _containing_bins(pos, pos + width)
    return any(a <= start and end <= b for bid in matching
               for a, b in bins.get(bid, ()))


def _validate_bai(path, contigs, blocks, spans, boundaries, no_coordinate, deadline):
    _remaining(deadline)
    raw = _read_bounded(path, MAX_BAI_BYTES, "index_validation_failed", deadline=deadline)
    reader = _BinaryReader(raw)
    _require(reader.take(4) == b"BAI\x01" and reader.u32() == len(contigs), "index_validation_failed")
    since_check = 0

    def budgeted(items):
        nonlocal since_check
        for item in items:
            since_check += 1
            if since_check == 256:
                _remaining(deadline)
                since_check = 0
            yield item

    _array_budget(_payload_pages(4 * sys.getsizeof({})), deadline)
    by_ref = defaultdict(list)
    span_starts, span_ends = {}, {}
    pointer = struct.calcsize("@P")
    for item in budgeted(spans):
        # Existing tables, lists and span tuples remain live during replacement.
        # Admit all possible replacement allocations before this span mutates
        # either append-only integer-key map or its per-reference list.
        growth = (_payload_pages(4 * sys.getsizeof(span_starts))
                  + _payload_pages(4 * sys.getsizeof(span_ends)))
        if item[2] >= 0:
            placed = by_ref.get(item[2])
            if placed is None:
                growth += _payload_pages(4 * sys.getsizeof(by_ref))
                growth += _payload_pages(sys.getsizeof([]) + 8 * pointer)
            else:
                growth += _payload_pages(sys.getsizeof(placed)
                                         + 2 * (len(placed) + 1) * pointer)
        _array_budget(growth, deadline)
        span_starts[item[0]], span_ends[item[1]] = item, item
        if item[2] >= 0:
            by_ref[item[2]].append(item)

    def virtual(value):
        compressed, inner = value >> 16, value & 65535
        _require(compressed in blocks and inner <= blocks[compressed][1], "index_validation_failed")
        absolute = blocks[compressed][0] + inner
        _require(absolute in boundaries, "index_validation_failed")
        return absolute

    for rid, (_, length) in enumerate(contigs):
        _remaining(deadline)
        nbin = reader.u32()
        _require(nbin <= 37451, "index_validation_failed")
        normal, metadata, seen = {}, None, set()
        chunk_first = chunk_last = None
        for _ in budgeted(range(nbin)):
            bid, count = reader.u32(), reader.u32()
            _require(bid <= 37450 and bid != 37449 and bid not in seen
                     and count <= (len(raw) - reader.pos) // 16, "index_validation_failed")
            seen.add(bid)
            if bid == 37450:
                _require(count == 2, "index_validation_failed")
                begin, end, mapped, unmapped = (reader.u64() for _ in range(4))
                metadata = (virtual(begin), virtual(end), mapped, unmapped)
            else:
                chunks = []
                for _ in budgeted(range(count)):
                    begin, end = reader.u64(), reader.u64()
                    a, b = virtual(begin), virtual(end)
                    _require(begin < end and a < b, "index_validation_failed")
                    first_record, last_record = span_starts.get(a), span_ends.get(b)
                    _require(first_record is not None and last_record is not None
                             and first_record[2] == last_record[2] == rid
                             and bid in _containing_bins(first_record[3], first_record[3] + first_record[4])
                             and bid in _containing_bins(last_record[3], last_record[3] + last_record[4]),
                             "index_validation_failed")
                    previous = chunks[-1] if chunks else None
                    _require(previous is None or previous[0] < a
                             or (previous[0] == a and previous[1] <= b), "index_validation_failed")
                    if previous is None or previous[0] != a or previous[1] != b:
                        # Admit the tuple and a possible replacement vector while
                        # the previous chunks and their list storage remain live.
                        list_growth = sys.getsizeof(chunks) + 2 * (len(chunks) + 1) * pointer
                        _array_budget(_payload_pages(sys.getsizeof((0, 0)))
                                      + _payload_pages(list_growth), deadline)
                        chunks.append((a, b))
                        chunk_first = a if chunk_first is None else min(chunk_first, a)
                        chunk_last = b if chunk_last is None else max(chunk_last, b)
                normal[bid] = chunks
        count = reader.u32()
        _require(count <= 2**17 and count <= (length + 16383) // 16384, "index_validation_failed")
        linear_bounds = []
        first_offset = last_offset = None
        first_window = count
        for window in budgeted(range(count)):
            value = reader.u64()
            position = virtual(value) if value else None
            linear_bounds.append(position)
            if position is not None:
                _require(last_offset is None or last_offset <= position, "index_validation_failed")
                if first_offset is None:
                    first_window, first_offset = window, position
                last_offset = position
        # The loader fills interior gaps from the right. For prefix queries,
        # trailing gaps retain the last offset and leading gaps stay unset.
        following = last_offset
        for window in budgeted(range(count - 1, first_window, -1)):
            if linear_bounds[window] is None:
                linear_bounds[window] = following
            else:
                following = linear_bounds[window]
        placed = by_ref.get(rid, ())
        if placed:
            first, last = placed[0][:2]
            mapped = 0
            for item in budgeted(placed):
                first, last = min(first, item[0]), max(last, item[1])
                mapped += not (item[5] & 4)
            _require(metadata == (first, last, mapped, len(placed) - mapped)
                     and (first, last) == (chunk_first, chunk_last)
                     and (first_offset is None or first <= first_offset <= last_offset <= last),
                     "index_validation_failed")
            for item in placed:
                start, _, _, pos, width, _, _ = item
                _remaining(deadline)
                _require(_bai_record_covered(normal, item), "index_validation_failed")
                # Placed unmapped records also have one-base index spans.
                last_window = (pos + width - 1) >> 14
                _require(last_window < len(linear_bounds), "index_validation_failed")
                bound = linear_bounds[last_window]
                _require(bound is None or bound <= start, "index_validation_failed")
        else:
            _require(not normal and metadata is None and count == 0, "index_validation_failed")
    remaining = len(raw) - reader.pos
    _require(remaining in (0, 8), "index_validation_failed")
    effective_no_coordinate = reader.u64() if remaining else 0
    _require(effective_no_coordinate == no_coordinate, "index_validation_failed")
    _require(reader.pos == len(raw), "index_validation_failed")
    _remaining(deadline)


def _validate_alignment_outputs(snapshot, *, contigs, read_group, sam_path: Path,
                                bam_path: Path, bai_path: Path, decoded_path: Path,
                                indexed_path: Path, deadline: float) -> dict:
    _verify_snapshot(snapshot, deadline)
    _require(tuple(contigs) and len(dict(contigs)) == len(contigs)
             and all(type(name) is str and type(length) is int and 0 < length < 2**29
                     for name, length in contigs), "header_reference_mismatch")
    _require(read_group == _read_group(snapshot), "header_reference_mismatch")
    contig_names = {name.encode(): i for i, (name, _) in enumerate(contigs)}
    source = indexed = native = physical = None
    initiating_error = None
    try:
        source = _iter_sam(sam_path, contigs, read_group, deadline, contig_names=contig_names)
        source_header = next(source)
        source_records, projected_records, recoveries = _source_sam_proof(
            snapshot, source, deadline=deadline, readback_deadline=deadline)
        indexed = _iter_sam(indexed_path, contigs, read_group, deadline, sorted_required=True,
                            contig_names=contig_names)
        indexed_header = next(indexed)
        indexed_records = Counter(_record_hash(r, deadline=deadline) for r in indexed)
        native = _iter_sam(decoded_path, contigs, read_group, deadline, sorted_required=True,
                           contig_names=contig_names)
        native_header = next(native)
        _require(indexed_header == native_header, "index_validation_failed")
        _require(_check_header(source_header, contigs, read_group, sorted_required=False, normalized=True)
                 == _check_header(native_header, contigs, read_group, sorted_required=True, normalized=True),
                 "header_reference_mismatch")
        physical = _BgzfReader(bam_path, deadline)
        spans, full_records = [], Counter()
        accounting = _Accounting(snapshot, read_group, source_records)
        header = _bam_header(physical, contigs, read_group)
        _require(header == native_header, "header_reference_mismatch")
        boundaries = {physical.pos}
        previous = None
        while True:
            _remaining(deadline)
            item = _bam_record(physical, contigs, deadline=deadline)
            if item is None:
                break
            record, span = item
            decoded = next(native, None)
            _require(decoded is not None, "malformed_output")
            decoded_key = _record_hash(decoded, deadline=deadline)
            if _record_hash(record, readback_deadline=deadline) != decoded_key:
                projected = replace(record, quality=None)
                _require(record.quality == b"*" and record.sequence is not None
                         and len(record.sequence) == 1
                         and _record_hash(projected, readback_deadline=deadline) == decoded_key,
                         "malformed_output")
                _consume_record(recoveries, _record_hash(projected, deadline=deadline), "malformed_output")
            key = (record.rid if record.rid >= 0 else len(contigs), record.pos)
            _require(previous is None or previous <= key, "coordinate_order_mismatch")
            previous = key
            # These insertion-only containers can replace their storage while
            # the decoded record and existing validation tables remain live.
            list_growth = sys.getsizeof(spans) + 2 * (len(spans) + 1) * struct.calcsize("@P")
            _array_budget(_payload_pages(list_growth)
                          + _payload_pages(4 * sys.getsizeof(boundaries)), deadline)
            spans.append(span)
            boundaries.add(span[0])
            boundaries.add(span[1])
            record_key = accounting.add(record, deadline=deadline)
            full_records[record_key] += 1
        _require(next(native, None) is None, "malformed_output")
        physical.finish()
        result = accounting.finish()
        _require(full_records == source_records and not recoveries, "primary_accounting_mismatch")
        _require(projected_records == indexed_records, "index_validation_failed")
        try:
            _validate_bai(bai_path, contigs, physical.blocks, spans, boundaries,
                          result["no_coordinate"], deadline)
        except _Failure as error:
            if error.code in ("deadline_exceeded", "resource_limit_exceeded"):
                raise
            raise _Failure("index_validation_failed") from None
        _verify_snapshot(snapshot, deadline)
        return result
    except BaseException as error:
        initiating_error = error
        raise
    finally:
        owned_readers = (("physical", physical), ("native", native),
                         ("indexed", indexed), ("source", source))
        physical = native = indexed = source = None
        target, notes = initiating_error, []
        for name, reader in owned_readers:
            if reader is not None:
                try:
                    reader.close()
                except BaseException as error:
                    if target is None or (isinstance(error, (KeyboardInterrupt, SystemExit))
                                          and not isinstance(target, (KeyboardInterrupt, SystemExit))):
                        target = error
                    notes.append("_validate_alignment_outputs." + name + ": "
                                 + type(error).__name__[:64])
        if target is not None:
            try:
                retained = getattr(target, "__notes__", [])
                if type(retained) is list:
                    for note in notes[:max(0, 8 - len(retained))]:
                        target.add_note(note)
            except BaseException:
                pass
            if target is not initiating_error:
                if initiating_error is not None:
                    raise target from initiating_error
                raise target


def _bind_output(path, maximum, deadline):
    with _open_read(path, maximum, "promotion_failed") as stream:
        before = _fingerprint(os.fstat(stream.fileno()))
        digest, count = hashlib.sha256(), 0
        while True:
            _remaining(deadline)
            part = stream.read(1048576)
            if not part:
                break
            digest.update(part)
            count += len(part)
            _require(count <= maximum, "promotion_failed")
        after = _fingerprint(os.fstat(stream.fileno()))
    _require(before == after == _fingerprint(path.lstat()) and count == before[2],
             "promotion_failed")
    return {"sha256": digest.hexdigest(), "size_bytes": count, "fingerprint": before}


def _verify_output_bindings(bindings, deadline):
    for path, expected in bindings.items():
        observed = _verify_file_identity(path, expected["sha256"], expected["size_bytes"],
                                         deadline, "promotion_failed")
        _require(observed == expected, "promotion_failed")


def _read_bound_artifacts(bam_path, bai_path, bindings, deadline):
    def read_payload(path, stream):
        _remaining(deadline)
        before = _fingerprint(os.fstat(stream.fileno()))
        binding = bindings[path]
        _require(before == binding["fingerprint"] and before[2] == binding["size_bytes"],
                 "promotion_failed")
        raw = stream.read(before[2])
        _require(len(raw) == before[2] and _fingerprint(os.fstat(stream.fileno())) == before,
                 "malformed_output")
        _require(_sha(raw) == binding["sha256"], "promotion_failed")
        return raw

    with _owned_context(_open_read(bam_path, MAX_BAM_BYTES, "malformed_output"), "bam.close") as bam, \
            _owned_context(_open_read(bai_path, MAX_BAI_BYTES, "malformed_output"), "bai.close") as bai:
        # Both bytes objects survive promotion. Charge the actual stream buffers
        # and room for each bytes header and allocator page rounding before reading.
        page = os.sysconf("SC_PAGE_SIZE")
        needed = sys.getsizeof(bam) + sys.getsizeof(bai)
        for path in (bam_path, bai_path):
            size = bindings[path]["size_bytes"] + sys.getsizeof(b"")
            needed += ((size + page - 1) // page) * page
        _array_budget(needed, deadline)
        return read_payload(bam_path, bam), read_payload(bai_path, bai)


def _final_identity_readback(bindings, observed):
    for path, expected in bindings.items():
        _require(_fingerprint(path.lstat()) == expected["fingerprint"], "promotion_failed")
    _index_inventory(observed.index_prefix)
    _require(type(observed.index_view) is _IndexView, "index_identity_mismatch")
    observed.index_view.check_identities()
    for path, expected, code in observed.identities:
        _require(_fingerprint(path.lstat()) == expected["fingerprint"], code)


def _parent_ids(accepted):
    mates = accepted["input_mates"]
    return [
        "fastq-r1:sha256:" + mates["r1"]["content_sha256"],
        "fastq-r2:sha256:" + mates["r2"]["content_sha256"],
        "input-profile:sha256:" + accepted["input_profile_sha256"],
        "parameters:sha256:" + accepted["parameter_profile_sha256"],
        "reference-binding:sha256:" + _sha(_canonical(accepted["reference_binding"])),
        "executor-binding:sha256:" + _sha(_canonical(accepted["executor_binding"])),
    ]


def _artifact_manifest(kind, content, parents):
    digest = _sha(content)
    return {"schema_version": "1.0.0", "artifact_id": kind.lower() + ":sha256:" + digest,
            "artifact_kind": kind, "media_type": "application/octet-stream",
            "sha256": digest, "size_bytes": len(content),
            "producer_execution_profile_id": EXECUTION_PROFILE_ID,
            "parent_artifact_ids": parents}


def _validate_accounting(accepted):
    """Apply the same accounting identities to promoted and saved results."""
    counts = accepted["accounting"]
    # Bounded JSON capture already refuses floats on public paths. Keep this
    # arithmetic boundary independently restricted to exact integer counts.
    count_names = ("pairs", "primary", "primary_mapped", "primary_unmapped",
                   "secondary", "supplementary", "secondary_and_supplementary",
                   "nonprimary_union", "records", "no_coordinate")
    _require(type(accepted["pair_count"]) is int
             and all(type(counts[name]) is int for name in count_names), "promotion_failed")
    _require(counts["pairs"] == accepted["pair_count"]
             and counts["primary"] == 2 * counts["pairs"]
             and counts["primary_mapped"] + counts["primary_unmapped"] == counts["primary"]
             and counts["nonprimary_union"] == counts["secondary"] + counts["supplementary"]
                 - counts["secondary_and_supplementary"]
             and counts["secondary_and_supplementary"] <= min(counts["secondary"], counts["supplementary"])
             and counts["records"] == counts["primary"] + counts["nonprimary_union"]
             and counts["no_coordinate"] <= counts["primary_unmapped"] + counts["nonprimary_union"]
             and counts["orientation_restored_multiplicity_equal_FASTQ"] is True, "promotion_failed")


def _promote(bam_bytes: bytes, bai_bytes: bytes, accepted_alignment: dict) -> PairedReadAlignmentResult:
    """Create the immutable pair only after both identities and the closed schema pass."""
    _require(type(bam_bytes) is bytes and 0 < len(bam_bytes) <= MAX_BAM_BYTES
             and type(bai_bytes) is bytes and 0 < len(bai_bytes) <= MAX_BAI_BYTES, "promotion_failed")
    accepted = json.loads(_capture_json(accepted_alignment, MAX_RESULT_BYTES, "output_schema_failed"))
    payload = _payload(accepted)
    _validate_export(payload)
    profiles = _load_profiles()
    reference, executor = profiles["reference"], profiles["executor"]
    expected_reference = {
        "profile_id": REFERENCE_PROFILE_ID, "profile_sha256": PROFILE_FILES["reference"][1],
        "fasta_sha256": reference["fasta"]["sha256"], "fai_sha256": reference["fai"]["sha256"],
        "dictionary_sha256": reference["dictionary"]["sha256"],
        "index_files": {suffix: reference["index_files"][suffix]["sha256"] for suffix in INDEX_SUFFIXES},
        "contig_dictionary_sha256": reference["contig_dictionary_sha256"],
    }
    expected_executor = {
        "profile_id": EXECUTOR_PROFILE_ID, "profile_sha256": PROFILE_FILES["executor"][1],
        "bwa_sha256": executor["executors"]["bwa"]["sha256"],
        "samtools_sha256": executor["executors"]["samtools"]["sha256"],
        "runtime_libraries_sha256": executor["runtime_libraries_sha256"],
        "zlib_compile_version": zlib.ZLIB_VERSION,
        "zlib_runtime_version": zlib.ZLIB_RUNTIME_VERSION,
    }
    _require(accepted["reference_binding"] == expected_reference
             and accepted["executor_binding"] == expected_executor
             and accepted["parameter_profile_sha256"] == _sha(_canonical(profiles["alignment"]["parameters"]))
             and accepted["assessments"] == _ASSESSMENTS, "promotion_failed")
    _validate_accounting(accepted)
    bam_manifest = _artifact_manifest("BAM", bam_bytes, _parent_ids(accepted))
    bai_manifest = _artifact_manifest("BAI", bai_bytes, [bam_manifest["artifact_id"]])
    _require(accepted["bam_artifact"] == bam_manifest and accepted["bai_artifact"] == bai_manifest,
             "promotion_failed")
    for manifest, data in ((bam_manifest, bam_bytes), (bai_manifest, bai_bytes)):
        _require(verify_artifact_bytes(manifest, data).passed, "promotion_failed")
    artifacts = tuple(PreparedAlignmentArtifact(
        manifest["artifact_id"], manifest["artifact_kind"], manifest["media_type"], data,
        manifest["sha256"], manifest["size_bytes"], manifest["producer_execution_profile_id"],
        tuple(manifest["parent_artifact_ids"]))
        for manifest, data in ((bam_manifest, bam_bytes), (bai_manifest, bai_bytes)))
    return PairedReadAlignmentResult(_canonical(payload), artifacts)


def _workspace(resources):
    _require(type(resources) is AlignmentResources, "resource_unavailable")
    try:
        root = Path(resources.private_work_root)
        st = root.lstat()
        _require(root.is_absolute() and root.resolve() == root and stat.S_ISDIR(st.st_mode)
                 and st.st_uid == os.geteuid() and not st.st_mode & 0o022, "resource_unavailable")
        result = Path(tempfile.mkdtemp(prefix="paired-alignment-", dir=root))
        os.chmod(result, 0o700)
        _require(result.resolve() == result and result.stat().st_uid == os.geteuid(),
                 "resource_unavailable")
        return result
    except (OSError, TypeError, ValueError):
        raise _Failure("resource_unavailable") from None


def _save_terminal(workspace, result, started, *, replace=False, deadline=None, maximum=None):
    """Seal success after all acceptance checks and deadline admission.

    The final seal rename may finish after the cutoff. Its successful completion
    is final; no refusal-capable acceptance check follows it.
    This is an atomic publication point in the live filesystem, not a power-loss
    durability guarantee. The pending result and seal contents are fsynced, but
    the workspace and its parent directory are not. After a host crash, require
    the complete saved-result, seal and artifact verification before reuse.
    """
    _require(not replace or not result.is_valid, "promotion_failed")
    refusal_deadline = deadline if not result.is_valid else None
    if refusal_deadline is not None:
        _remaining(refusal_deadline)
    result_replaced = False
    if result.is_valid:
        _require(deadline is not None and maximum is not None
                 and not (workspace / "result.json").exists()
                 and not (workspace / "terminal.json").exists(), "promotion_failed")
        result_path, terminal_path = workspace / "result.pending", workspace / "terminal.pending"
    else:
        if replace:
            # Seal removal is mandatory before touching another canonical document.
            (workspace / "terminal.json").unlink(missing_ok=True)
            cleanup_error, cancellation_error, notes = None, None, []
            result_unlink_error = None
            for name in ("result.json", "result.pending", "terminal.pending",
                         "result.json.replacement", "terminal.json.replacement"):
                try:
                    if refusal_deadline is not None:
                        _remaining(refusal_deadline)
                    (workspace / name).unlink(missing_ok=True)
                except BaseException as error:
                    if name == "result.json" and isinstance(error, OSError):
                        result_unlink_error = error
                    elif cleanup_error is None:
                        cleanup_error = error
                    if cancellation_error is None and isinstance(error, (KeyboardInterrupt, SystemExit)):
                        cancellation_error = error
                    notes.append("_save_terminal.unlink_" + name + ": " + type(error).__name__[:64])
            if result_unlink_error is not None and cancellation_error is None:
                # The seal is gone. A refused unlink can still permit atomic replacement.
                try:
                    _private_json(workspace / "result.json", result.to_dict(), replace=True,
                                  deadline=refusal_deadline)
                    result_replaced = True
                except Exception as error:
                    cleanup_error = result_unlink_error
                    notes.append("_save_terminal.replace_result: " + type(error).__name__[:64])
            if cancellation_error is not None:
                cleanup_error = cancellation_error
            if cleanup_error is not None:
                try:
                    retained = getattr(cleanup_error, "__notes__", [])
                    if type(retained) is list:
                        for note in notes[:max(0, 8 - len(retained))]:
                            cleanup_error.add_note(note)
                except BaseException:
                    pass
                raise cleanup_error
        result_path, terminal_path = workspace / "result.json", workspace / "terminal.json"
    if not result_replaced:
        _private_json(result_path, result.to_dict(), deadline=refusal_deadline)
    _private_json(terminal_path, {
        "capability_id": CAPABILITY_ID,
        "status": result.to_dict()["canonical_status"],
        "wall_seconds": round(time.monotonic() - started, 6),
        "result_sha256": _sha(result._canonical_json),
        "artifact_ids": [artifact.artifact_id for artifact in result.artifacts],
    }, deadline=refusal_deadline)
    if result.is_valid:
        _require(_owned_size(workspace) <= maximum, "resource_limit_exceeded")
        _remaining(deadline)
        os.rename(result_path, workspace / "result.json")
        _remaining(deadline)
        # Admit the final seal before cutoff; successful completion may occur later.
        # No refusal-capable acceptance operation follows this commit point.
        os.rename(terminal_path, workspace / "terminal.json")


def align_paired_fastq(
    r1: bytes, r2: bytes, input_profile: dict[str, object], *,
    execution_profile: dict[str, object],
    resources: AlignmentResources,
    timeout_seconds: int = 3600,
) -> PairedReadAlignmentResult:
    """Run the single explicitly selected local profile.

    Input bytes are validated while producing owned snapshots; native alignment
    consumes sealed copies of those exact bytes. Resource acquisition, index
    construction, alternate executors and default-route activation are absent.
    Private command/SAM evidence remains in a unique caller-owned work directory.
    One shared deadline governs success admission and the result rename. An
    admitted final terminal-seal rename may finish later and still return VALID.
    That seal provides atomic publication, not guaranteed persistence across a
    host crash or power loss: workspace and parent directory entries are not
    fsynced. After restart, verify the complete saved result, seal and both
    artifact files before reuse; missing or mismatched evidence is not success.
    Refusal cleanup may outlast that deadline; exhausted refusals return without
    starting diagnostic persistence or rereading the result schema.
    """
    started = time.monotonic()
    workspace, snapshot, observed = None, None, None
    result, initiating_error, refusal_code = None, None, None
    deadline = None
    try:
        _require(type(timeout_seconds) is int and 1 <= timeout_seconds <= 3600, "deadline_exceeded")
        deadline = started + timeout_seconds
        _remaining(deadline)
        profiles = _load_profiles()
        execution_json = _capture_json(execution_profile, 4096, "unsupported_execution_profile")
        _require(execution_json == _canonical(profiles["execution"]), "unsupported_execution_profile")
        # Check schema validation before capturing inputs or creating a workspace.
        _validate_export(_payload(code="resource_unavailable"), deadline=deadline)
        input_json = _capture_input_profile(input_profile)
        workspace = _workspace(resources)
        snapshot = _snapshot_inputs(r1, r2, json.loads(input_json), workspace, deadline)
        read_group = _read_group(snapshot)
        observed = _observe_resources(resources, workspace, deadline, profiles)
        _verify_snapshot(snapshot, deadline)
        parameters = profiles["alignment"]["parameters"]
        bwa_fd, samtools_fd = observed.executable_fds
        bwa, samtools = f"/proc/self/fd/{bwa_fd}", f"/proc/self/fd/{samtools_fd}"
        read_group_argument = (r"@RG\tID:" + read_group["ID"] + r"\tSM:" + read_group["SM"]
                               + r"\tPL:" + read_group["PL"])
        native_sam = workspace / "native.sam"
        canonical_sam = workspace / "canonical.sam"
        bam_path, bai_path = workspace / "alignment.bam", workspace / "alignment.bam.bai"
        decoded_path, indexed_path = workspace / "decoded.sam", workspace / "indexed.sam"
        _require(type(observed.index_view) is _IndexView, "index_identity_mismatch")
        try:
            _command(
                profiles, workspace, "alignment",
                [bwa, *parameters["bwa_mem"], "-R", read_group_argument,
                 str(observed.index_view.prefix), *(f"/proc/self/fd/{fd}" for fd in snapshot.fds)],
                deadline, "alignment", stdout_path=native_sam, output=MAX_SAM_BYTES,
                pass_fds=(bwa_fd, *snapshot.fds, *observed.index_view.fds),
                index_view=observed.index_view,
                runtime_guard=(observed.runtime_guards or {}).get("bwa"), cpu=observed.cpu,
            )
            bindings = {native_sam: _bind_output(native_sam, MAX_SAM_BYTES, deadline)}
        except BaseException as error:
            try:
                observed.index_view.close()
            except BaseException as cleanup_error:
                if (isinstance(cleanup_error, (KeyboardInterrupt, SystemExit))
                        and not isinstance(error, (KeyboardInterrupt, SystemExit))):
                    raise cleanup_error from error
                try:
                    notes = getattr(error, "__notes__", [])
                    if type(notes) is list and len(notes) < 8:
                        error.add_note("align_paired_fastq.index_close: "
                                       + type(cleanup_error).__name__[:64])
                except BaseException:
                    pass
            raise
        else:
            observed.index_view.retire()
        _verify_snapshot(snapshot, deadline)
        bindings[canonical_sam] = _normalize_sam_header(
            native_sam, canonical_sam, contigs=observed.contigs,
            read_group=read_group, deadline=deadline,
        )
        _verify_output_bindings(bindings, deadline)
        with _open_read(canonical_sam, MAX_SAM_BYTES, "promotion_failed") as canonical_input:
            canonical_fd = canonical_input.fileno()
            _command(
                profiles, workspace, "sort",
                [samtools, *parameters["samtools_sort"], "-T", str(workspace / "sort-tmp"),
                 "-o", str(bam_path), f"/proc/self/fd/{canonical_fd}"], deadline, "sort",
                pass_fds=(samtools_fd, canonical_fd),
                runtime_guard=(observed.runtime_guards or {}).get("samtools"), cpu=observed.cpu,
                sort_input=(canonical_fd, bindings[canonical_sam], bindings[native_sam]),
            )
        _verify_output_bindings(bindings, deadline)
        _restore_sam_quality_sentinels(
            snapshot, contigs=observed.contigs, read_group=read_group,
            sam_path=canonical_sam, bam_path=bam_path, deadline=deadline,
        )
        _command(
            profiles, workspace, "index",
            [samtools, *parameters["samtools_index"], str(bam_path), str(bai_path)],
            deadline, "decode", file_bytes=MAX_BAI_BYTES, pass_fds=(samtools_fd,),
            runtime_guard=(observed.runtime_guards or {}).get("samtools"), cpu=observed.cpu,
        )
        _command(
            profiles, workspace, "decode",
            [samtools, *parameters["samtools_view"], str(bam_path)], deadline, "decode",
            stdout_path=decoded_path, output=MAX_SAM_BYTES, pass_fds=(samtools_fd,),
            runtime_guard=(observed.runtime_guards or {}).get("samtools"), cpu=observed.cpu,
        )
        _command(
            profiles, workspace, "indexed",
            [samtools, *parameters["samtools_indexed_view"], str(bam_path), str(bai_path),
             *(name for name, _ in observed.contigs), "*"], deadline, "decode",
            stdout_path=indexed_path, output=MAX_SAM_BYTES, pass_fds=(samtools_fd,),
            runtime_guard=(observed.runtime_guards or {}).get("samtools"), cpu=observed.cpu,
        )
        bindings.update({path: _bind_output(path, maximum, deadline) for path, maximum in (
            (decoded_path, MAX_SAM_BYTES), (indexed_path, MAX_SAM_BYTES),
            (bam_path, MAX_BAM_BYTES), (bai_path, MAX_BAI_BYTES))})
        _private_json(workspace / "validated-output-identities.json",
                      {path.name: row for path, row in bindings.items()})
        accounting = _validate_alignment_outputs(
            snapshot, contigs=observed.contigs, read_group=read_group,
            sam_path=canonical_sam, bam_path=bam_path, bai_path=bai_path,
            decoded_path=decoded_path, indexed_path=indexed_path, deadline=deadline,
        )
        _verify_resources(observed, deadline)
        _verify_snapshot(snapshot, deadline)
        _capacity(workspace, profiles)
        _verify_output_bindings(bindings, deadline)
        bam_bytes, bai_bytes = _read_bound_artifacts(bam_path, bai_path, bindings, deadline)
        _final_identity_readback(bindings, observed)
        _remaining(deadline)
        profile = json.loads(snapshot.profile_json)
        declared = {key: profile[key] for key in (
            "declared_case_id", "declared_sample_id", "declared_specimen_id",
            "declared_read_group_id", "declared_run")}
        accepted = {
            "input_profile_sha256": snapshot.input_profile_sha256,
            "input_mates": {mate: {"content_sha256": row["sha256"], "size_bytes": row["size_bytes"]}
                            for mate, row in zip(("r1", "r2"), snapshot.identities)},
            "pair_count": snapshot.pair_count,
            "reference_binding": observed.reference_binding,
            "executor_binding": observed.executor_binding,
            "parameter_profile_sha256": _sha(_canonical(parameters)),
            "declared_identity_binding_sha256": _sha(_canonical(declared)),
            "accounting": accounting, "assessments": dict(_ASSESSMENTS),
        }
        accepted["bam_artifact"] = _artifact_manifest("BAM", bam_bytes, _parent_ids(accepted))
        accepted["bai_artifact"] = _artifact_manifest("BAI", bai_bytes, [accepted["bam_artifact"]["artifact_id"]])
        result = _promote(bam_bytes, bai_bytes, accepted)
        _final_identity_readback(bindings, observed)
        _remaining(deadline)
        owners, snapshot, observed = (snapshot, observed), None, None
        cleanup_error, cancellation, notes = None, None, []
        for owner in owners:
            try:
                owner.close()
            except BaseException as error:
                if isinstance(error, (KeyboardInterrupt, SystemExit)) and cancellation is None:
                    cancellation = error
                if cleanup_error is None:
                    cleanup_error = error
                notes.append("align_paired_fastq.preseal_" + type(owner).__name__
                             + ": " + type(error).__name__[:64])
        if cancellation is not None:
            cleanup_error = cancellation
        if cleanup_error is not None:
            try:
                retained = getattr(cleanup_error, "__notes__", [])
                if type(retained) is list:
                    for note in notes[:max(0, 8 - len(retained))]:
                        cleanup_error.add_note(note)
            except BaseException:
                pass
            raise cleanup_error
        _remaining(deadline)
        _save_terminal(workspace, result, started, deadline=deadline,
                       maximum=profiles["alignment"]["resource_budget"]["mutable_output_bytes"])
        return result
    except _Failure as error:
        initiating_error, refusal_code = error, error.code
    except MemoryError as error:
        initiating_error, refusal_code = error, "resource_limit_exceeded"
    except (OSError, TypeError, ValueError, KeyError, IndexError, OverflowError, struct.error) as error:
        initiating_error, refusal_code = error, "malformed_output"
    except BaseException as error:
        initiating_error = error
        raise
    finally:
        preserved_error = initiating_error
        owners, snapshot, observed = (snapshot, observed), None, None
        notes = []
        for owner in owners:
            if owner is not None:
                try:
                    owner.close()
                except BaseException as cleanup_error:
                    if (isinstance(cleanup_error, (KeyboardInterrupt, SystemExit))
                            and not isinstance(preserved_error, (KeyboardInterrupt, SystemExit))):
                        preserved_error = cleanup_error
                    notes.append("align_paired_fastq.failure_" + type(owner).__name__
                                 + ": " + type(cleanup_error).__name__[:64])
        if preserved_error is not None:
            try:
                retained = getattr(preserved_error, "__notes__", [])
                if type(retained) is list:
                    for note in notes[:max(0, 8 - len(retained))]:
                        preserved_error.add_note(note)
            except BaseException:
                pass
        if preserved_error is not initiating_error:
            raise preserved_error from initiating_error
    result = _refusal(refusal_code, initiating_error=initiating_error,
                      validate_export=_refusal_budget_available(deadline), deadline=deadline)
    if workspace is not None and _refusal_budget_available(deadline):
        try:
            replace = any((workspace / name).exists() for name in (
                "result.json", "terminal.json", "result.pending", "terminal.pending"))
            _save_terminal(workspace, result, started, replace=replace, deadline=deadline)
        except Exception as cleanup_error:
            # Preserve the initiating refusal; failed storage does not imply a saved terminal.
            if initiating_error is not None:
                try:
                    notes = getattr(initiating_error, "__notes__", [])
                    if type(notes) is list and len(notes) < 8:
                        initiating_error.add_note("align_paired_fastq.refusal_storage: "
                                                  + type(cleanup_error).__name__[:64])
                except Exception:
                    pass
        else:
            if replace and _refusal_budget_available(deadline):
                try:
                    _private_json(workspace / "promotion-refusal.json", result.to_dict(), deadline=deadline)
                except Exception as cleanup_error:
                    # Auxiliary logging cannot change a saved canonical refusal.
                    if initiating_error is not None:
                        try:
                            notes = getattr(initiating_error, "__notes__", [])
                            if type(notes) is list and len(notes) < 8:
                                initiating_error.add_note("align_paired_fastq.refusal_log: "
                                                          + type(cleanup_error).__name__[:64])
                        except Exception:
                            pass
    return result
