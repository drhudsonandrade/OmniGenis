"""Synthetic contract cases for paired-read alignment.

Constructed SAM/BAM/BAI vectors exercise validation and publication boundaries.
They are not evidence that a native aligner ran or that human mapping is accurate.
The physical encoders below follow the pinned SAM/BAM specification independently
of the capability implementation.
"""
from collections import Counter
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
import ctypes
import copy
from dataclasses import fields, FrozenInstanceError
import errno
import gzip
import hashlib
import importlib
import inspect
import io
import json
import math
import os
from pathlib import Path
import select
import signal
import socket
import struct
import subprocess
from types import SimpleNamespace
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from unittest.mock import patch
import zlib


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "paired_read_alignment"
CONTIGS = (("unit_ref", 50000),)
RG = {"ID": "synthetic:alignment-rg", "SM": "synthetic:alignment-sample", "PL": "ILLUMINA"}
CIGAR_CODES = "MIDNSHP=X"
BAM_CODES = "=ACMGRSVTWYHKDBN"
BGZF_EOF = bytes.fromhex("1f8b08040000000000ff0600424302001b0003000000000000000000")


def digest(value):
    return hashlib.sha256(value).hexdigest()


@contextmanager
def _fixture_group_capable_pin():
    """Model the group-capable kernel for tests with a synthetic Popen PID."""
    def probe(fd, sig, info, flags):
        if (sig, info, flags) != (0, None, 1 << 2):
            raise AssertionError("Unexpected group signal in probe-only fixture")
        os.fstat(fd)

    with patch.object(os, "pidfd_open", side_effect=lambda _: os.open(os.devnull, os.O_RDONLY)), \
         patch.object(signal, "pidfd_send_signal", side_effect=probe):
        yield


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("ascii")


def reverse_complement(value):
    return value.translate(bytes.maketrans(b"ACGTN", b"TGCAN"))[::-1]


def module():
    return importlib.import_module("omnigenis.capabilities.paired_read_alignment")


def fixture_pair():
    return ((FIXTURES / "valid-r1.fastq").read_bytes(), (FIXTURES / "valid-r2.fastq").read_bytes())


def bound_profile(r1, r2):
    value = json.loads((FIXTURES / "input-profile.json").read_text())
    for name, data in (("r1", r1), ("r2", r2)):
        value[name]["content_sha256"] = digest(data)
        value[name]["size_bytes"] = len(data)
    return value


def execution_profile():
    return json.loads((ROOT / "resources/execution-profiles/paired-fastq-alignment-v1.json").read_text())


def synthetic_reference():
    seed = b"OmniGenis synthetic alignment unit reference v1"
    result = bytearray()
    counter = 0
    while len(result) < 50000:
        result.extend(b"ACGT"[byte & 3] for byte in hashlib.sha256(seed + b":" + str(counter).encode()).digest())
        counter += 1
    return bytes(result[:50000])


def fastq_records(data, mate):
    lines = data.splitlines()
    assert len(lines) % 4 == 0
    return [(lines[i].split(b" ", 1)[0][1:], mate, lines[i + 1], lines[i + 3])
            for i in range(0, len(lines), 4)]


def make_pair_at(starts, *, read_length=150, eol=b"\n", include_n=False):
    reference = synthetic_reference()
    streams = [bytearray(), bytearray()]
    for ordinal, start in enumerate(starts):
        for mate in (1, 2):
            left = start if mate == 1 else start + 250
            sequence = reference[left:left + read_length]
            if mate == 2:
                sequence = reverse_complement(sequence)
            if include_n:
                sequence = sequence[:2] + b"N" + sequence[3:]
            quality = bytes(33 + (7 * j + ordinal + mate) % 41 for j in range(len(sequence)))
            header = f"@SYNTHALIGN:1:UNITONLY:1:1101:{ordinal + 1}:{ordinal + 1} {mate}:N:0:ACGT".encode()
            streams[mate - 1].extend(eol.join((header, sequence, b"+", quality)) + eol)
    return bytes(streams[0]), bytes(streams[1])


def record_vectors(r1, r2, starts=None):
    left, right = fastq_records(r1, 1), fastq_records(r2, 2)
    starts = starts if starts is not None else [600 + i * 311 for i in range(len(left))]
    records = []
    for ordinal, (one, two) in enumerate(zip(left, right)):
        start = starts[ordinal]
        for qname, mate, sequence, quality in (one, two):
            reverse = mate == 2
            records.append({
                "qname": qname, "flag": 147 if reverse else 99, "ref": 0,
                "pos": start + (250 if reverse else 0), "mapq": 60,
                "cigar": [(len(sequence), "M")], "next_ref": 0,
                "next_pos": start + (0 if reverse else 250),
                "tlen": -(250 + len(sequence)) if reverse else 250 + len(sequence),
                "seq": reverse_complement(sequence) if reverse else sequence,
                "qual": quality[::-1] if reverse else quality,
                "tags": [("NM", "i", sequence.count(b"N")), ("AS", "i", len(sequence) - sequence.count(b"N")),
                         ("RG", "Z", RG["ID"])],
            })
    return records


def header(contigs=CONTIGS, read_group=RG, *, coordinate=True, command=None):
    lines = ["@HD\tVN:1.6\tSO:" + ("coordinate" if coordinate else "unsorted")]
    lines += [f"@SQ\tSN:{name}\tLN:{length}" for name, length in contigs]
    lines.append("@RG\tID:" + read_group["ID"] + "\tSM:" + read_group["SM"] + "\tPL:" + read_group["PL"])
    pg = "@PG\tID:bwa-mem2\tPN:bwa-mem2\tVN:2.2.1"
    if command is not None:
        pg += "\tCL:" + command
    lines.append(pg)
    return ("\n".join(lines) + "\n").encode("ascii")


def sam_record(row, contigs=CONTIGS):
    reference = "*" if row["ref"] < 0 else contigs[row["ref"]][0]
    mate_reference = ("*" if row["next_ref"] < 0 else "=" if row["next_ref"] == row["ref"]
                      else contigs[row["next_ref"]][0])
    cigar = "".join(str(size) + op for size, op in row["cigar"]) or "*"
    seq = row["seq"].decode() if row["seq"] else "*"
    qual = row["qual"].decode() if row["qual"] is not None else "*"
    values = [row["qname"].decode(), str(row["flag"]), reference, str(row["pos"] + 1),
              str(row["mapq"]), cigar, mate_reference, str(row["next_pos"] + 1),
              str(row["tlen"]), seq, qual]
    for name, kind, value in row["tags"]:
        if kind == "B":
            subtype, items = value
            text = subtype + "," + ",".join(map(str, items))
        else:
            text = str(value)
        values.append(name + ":" + kind + ":" + text)
    return ("\t".join(values) + "\n").encode("ascii")


def reg2bin(start, end):
    end = max(start + 1, end) - 1
    for shift, base in ((14, 4681), (17, 585), (20, 73), (23, 9), (26, 1)):
        if start >> shift == end >> shift:
            return base + (start >> shift)
    return 0


def reference_end(row):
    return row["pos"] + sum(size for size, op in row["cigar"] if op in "MDN=X")


def auxiliary_bytes(tags):
    result = bytearray()
    formats = {"c": "b", "C": "B", "s": "h", "S": "H", "i": "i", "I": "I", "f": "f"}
    for name, kind, value in tags:
        result.extend(name.encode() + kind.encode())
        if kind in formats:
            result.extend(struct.pack("<" + formats[kind], value))
        elif kind == "A":
            result.extend(value.encode("ascii"))
        elif kind in ("Z", "H"):
            result.extend(value.encode("ascii") + b"\0")
        elif kind == "B":
            subtype, items = value
            result.extend(subtype.encode() + struct.pack("<i", len(items)))
            result.extend(struct.pack("<" + formats[subtype] * len(items), *items))
        else:
            raise AssertionError("Unsupported test-vector type")
    return bytes(result)


def bam_record(row):
    qname = row["qname"] + b"\0"
    sequence = row["seq"]
    base_codes = [BAM_CODES.index(chr(base)) for base in sequence]
    packed = bytes((base_codes[i] << 4) | (base_codes[i + 1] if i + 1 < len(base_codes) else 0)
                   for i in range(0, len(base_codes), 2))
    qualities = bytes([255]) * len(sequence) if row["qual"] is None else bytes(x - 33 for x in row["qual"])
    bin_id = reg2bin(max(0, row["pos"]), max(1, reference_end(row))) if row["ref"] >= 0 else 4680
    core = struct.pack("<iiIIiiii", row["ref"], row["pos"],
                       (bin_id << 16) | (row["mapq"] << 8) | len(qname),
                       (row["flag"] << 16) | len(row["cigar"]), len(sequence),
                       row["next_ref"], row["next_pos"], row["tlen"])
    cigar = b"".join(struct.pack("<I", (size << 4) | CIGAR_CODES.index(op)) for size, op in row["cigar"])
    body = core + qname + cigar + packed + qualities + auxiliary_bytes(row["tags"])
    return struct.pack("<i", len(body)) + body


def bgzf_block(data):
    compressor = zlib.compressobj(level=6, wbits=-15)
    payload = compressor.compress(data) + compressor.flush()
    total = 18 + len(payload) + 8
    assert total <= 65536
    prefix = b"\x1f\x8b\x08\x04" + b"\0" * 4 + b"\0\xff" + struct.pack("<H", 6)
    prefix += b"BC" + struct.pack("<HH", 2, total - 1)
    return prefix + payload + struct.pack("<II", zlib.crc32(data) & 0xFFFFFFFF, len(data))


def encode_bam_and_bai(records, contigs=CONTIGS, read_group=RG):
    text = header(contigs, read_group)
    raw = bytearray(b"BAM\1" + struct.pack("<i", len(text)) + text + struct.pack("<i", len(contigs)))
    for name, length in contigs:
        encoded = name.encode() + b"\0"
        raw.extend(struct.pack("<i", len(encoded)) + encoded + struct.pack("<i", length))
    positions = []
    for row in records:
        start = len(raw)
        raw.extend(bam_record(row))
        positions.append((start, len(raw)))
    compressed, blocks = bytearray(), []
    for offset in range(0, len(raw), 16000):
        data = bytes(raw[offset:offset + 16000])
        block = bgzf_block(data)
        blocks.append((offset, len(data), len(compressed), len(block)))
        compressed.extend(block)
    eof_offset = len(compressed)
    compressed.extend(BGZF_EOF)

    def virtual(offset):
        if offset == len(raw):
            return eof_offset << 16
        for start, length, packed_start, _ in blocks:
            if start <= offset < start + length:
                return (packed_start << 16) | (offset - start)
        raise AssertionError("Invalid independent virtual offset")

    indexed_positions = [(virtual(start), virtual(end)) for start, end in positions]
    bai = bytearray(b"BAI\1" + struct.pack("<i", len(contigs)))
    for ref in range(len(contigs)):
        bins = {}
        linear = []
        mapped = placed_unmapped = 0
        ref_offsets = []
        for row, offsets in zip(records, indexed_positions):
            if row["ref"] != ref:
                continue
            ref_offsets.append(offsets)
            if row["flag"] & 4:
                placed_unmapped += 1
                end = row["pos"] + 1
            else:
                mapped += 1
                end = reference_end(row)
            for window in range(row["pos"] >> 14, ((max(row["pos"] + 1, end) - 1) >> 14) + 1):
                while len(linear) <= window:
                    linear.append(0)
                if not linear[window] or offsets[0] < linear[window]:
                    linear[window] = offsets[0]
            bins.setdefault(reg2bin(row["pos"], end), []).append(offsets)
        if ref_offsets:
            bins[37450] = [(ref_offsets[0][0], ref_offsets[-1][1]), (mapped, placed_unmapped)]
        bai.extend(struct.pack("<i", len(bins)))
        for bin_id, chunks in sorted(bins.items()):
            bai.extend(struct.pack("<Ii", bin_id, len(chunks)))
            for begin, end in chunks:
                bai.extend(struct.pack("<QQ", begin, end))
        bai.extend(struct.pack("<i", len(linear)))
        for offset in linear:
            bai.extend(struct.pack("<Q", offset))
    bai.extend(struct.pack("<Q", sum(row["ref"] < 0 for row in records)))
    return bytes(compressed), bytes(bai), blocks


def write_vectors(directory, records, *, contigs=CONTIGS, read_group=RG):
    directory.mkdir()
    ordered = sorted(records, key=lambda row: (
        row["ref"] if row["ref"] >= 0 else 2**31,
        row["pos"] if row["pos"] >= 0 else 2**31, row["qname"], row["flag"]))
    bam, bai, blocks = encode_bam_and_bai(ordered, contigs, read_group)
    original = header(contigs, read_group, coordinate=False) + b"".join(sam_record(row, contigs) for row in records)
    decoded = header(contigs, read_group) + b"".join(sam_record(row, contigs) for row in ordered)
    values = {"sam_path": original, "bam_path": bam, "bai_path": bai,
              "decoded_path": decoded, "indexed_path": decoded}
    names = {"sam_path": "original.sam", "bam_path": "result.bam", "bai_path": "result.bam.bai",
             "decoded_path": "decoded.sam", "indexed_path": "indexed.sam"}
    paths = {}
    for key, data in values.items():
        p = directory / names[key]
        p.write_bytes(data)
        paths[key] = p
    return paths, blocks


def constructed_accepted(snapshot, r1, r2, paths, accounting):
    """Build a schema vector; published identities here do not qualify runtime."""
    alignment = json.loads((ROOT / "resources/alignment-profiles/paired-fastq-grch38-p14-bwa-mem2-v1.json").read_text())
    reference = json.loads((ROOT / "resources/reference-profiles/grch38-p14-ncbi-refseq-full-alignment-v1.json").read_text())
    executor = json.loads((ROOT / "resources/executor-profiles/bwa-mem2-2.3-sse41-samtools-1.25-v1.json").read_text())
    reference_binding = {
        "profile_id": reference["profile_id"],
        "profile_sha256": digest((ROOT / "resources/reference-profiles/grch38-p14-ncbi-refseq-full-alignment-v1.json").read_bytes()),
        "fasta_sha256": reference["fasta"]["sha256"], "fai_sha256": reference["fai"]["sha256"],
        "dictionary_sha256": reference["dictionary"]["sha256"],
        "index_files": {key: value["sha256"] for key, value in reference["index_files"].items()},
        "contig_dictionary_sha256": reference["contig_dictionary_sha256"],
    }
    executor_binding = {
        "profile_id": executor["profile_id"],
        "profile_sha256": digest((ROOT / "resources/executor-profiles/bwa-mem2-2.3-sse41-samtools-1.25-v1.json").read_bytes()),
        "bwa_sha256": executor["executors"]["bwa"]["sha256"],
        "samtools_sha256": executor["executors"]["samtools"]["sha256"],
        "runtime_libraries_sha256": executor["runtime_libraries_sha256"],
        "zlib_compile_version": zlib.ZLIB_VERSION,
        "zlib_runtime_version": zlib.ZLIB_RUNTIME_VERSION,
    }
    parameter_digest = digest(canonical(alignment["parameters"]))
    profile = bound_profile(r1, r2)
    declaration = {key: value for key, value in profile.items() if key.startswith("declared_")}
    parents = [
        "fastq-r1:sha256:" + digest(r1), "fastq-r2:sha256:" + digest(r2),
        "input-profile:sha256:" + snapshot.input_profile_sha256,
        "parameters:sha256:" + parameter_digest,
        "reference-binding:sha256:" + digest(canonical(reference_binding)),
        "executor-binding:sha256:" + digest(canonical(executor_binding)),
    ]

    def artifact(kind, value, parent_ids):
        return {"schema_version": "1.0.0", "artifact_id": kind.lower() + ":sha256:" + digest(value),
                "artifact_kind": kind, "media_type": "application/octet-stream", "sha256": digest(value),
                "size_bytes": len(value), "producer_execution_profile_id": "paired-fastq-alignment-v1",
                "parent_artifact_ids": parent_ids}
    bam, bai = paths["bam_path"].read_bytes(), paths["bai_path"].read_bytes()
    bam_artifact = artifact("BAM", bam, parents)
    bai_artifact = artifact("BAI", bai, [bam_artifact["artifact_id"]])
    return {
        "input_profile_sha256": snapshot.input_profile_sha256,
        "input_mates": {"r1": {"content_sha256": digest(r1), "size_bytes": len(r1)},
                        "r2": {"content_sha256": digest(r2), "size_bytes": len(r2)}},
        "pair_count": snapshot.pair_count, "reference_binding": reference_binding,
        "executor_binding": executor_binding, "parameter_profile_sha256": parameter_digest,
        "declared_identity_binding_sha256": digest(canonical(declaration)),
        "bam_artifact": bam_artifact, "bai_artifact": bai_artifact,
        "accounting": accounting, "assessments": alignment["assessments"],
    }


# Keep fallback outside the fixture worker so it cannot race its waits.
def _fixture_adopt_orphans():
    # Each caller is a dedicated, single-threaded fixture process. Retain
    # child statuses for its own waits, even if the launcher used auto-reap.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    lib=ctypes.CDLL(None,use_errno=True)
    if lib.prctl(36,1,0,0,0)!=0:
        raise OSError(ctypes.get_errno(),'fixture subreaper')

class _FixtureLateExit(TimeoutError):
    """The wait consumed this status after its admission window closed."""
    def __init__(self, status):
        super().__init__('fixture child exit observed outside its wait budget')
        self.status = status


def _fixture_wait(pid,end,*,cancelled=None,owner_exit=None):
    def active():
        return not (cancelled is not None and cancelled()) and time.monotonic() < end

    while active():
        if owner_exit is None:
            r,s=os.waitpid(pid,os.WNOHANG)
        else:
            # Record exact-owner consumption before delivering a pending terminal interrupt.
            previous=signal.pthread_sigmask(signal.SIG_BLOCK,{signal.SIGINT})
            try:
                if not active(): return None
                r,s=os.waitpid(pid,os.WNOHANG)
                if r:
                    owner_exit.append(s)
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK,previous)
        if r:
            if not active():
                raise _FixtureLateExit(s)
            return s
        remaining=end-time.monotonic()
        if remaining>0:
            time.sleep(min(.01,remaining))
    return None

def _fixture_cleanup_time():
    for _ in range(2):
        try: return time.monotonic()
        except (KeyboardInterrupt,InterruptedError): pass
    return None

def _fixture_finish_owner(pid,end,owner_exit):
    while True:
        now=_fixture_cleanup_time()
        if now is None or now>=end:
            return None
        if owner_exit:
            return owner_exit[0]
        try:
            return _fixture_wait(pid,end,owner_exit=owner_exit)
        except _FixtureLateExit:
            return None
        except (KeyboardInterrupt,InterruptedError):
            # The caller already has its primary cancellation and the cutoff is absolute.
            continue

def _fixture_poll(fds,timeout):
    watcher=select.poll()
    for fd in fds:
        watcher.register(fd,select.POLLIN)
    events=dict(watcher.poll(math.ceil(1000*max(0,timeout))))
    if any(mask & select.POLLNVAL for mask in events.values()):
        raise ValueError('invalid fixture poll descriptor')
    return events

def _fixture_kill_exact(pid, end, stopped=None):
    def check_cutoff():
        if time.monotonic() >= end:
            raise AssertionError('fixture stop cutoff exhausted')

    with ExitStack() as owned:
        check_cutoff()
        fd = os.pidfd_open(pid)
        _fixture_own_close(owned, lambda: os.close(fd), 'fixture stop pidfd close')
        # The census supplied a number. Establish direct-child eligibility on
        # the opened identity without consuming an exit needed by the waiter.
        check_cutoff()
        exit_info = os.waitid(os.P_PIDFD, fd, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        check_cutoff()
        if exit_info is None:
            try:
                signal.pidfd_send_signal(fd, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if stopped is not None:
            # The direct child is terminal or received a stop. Retain its wait
            # even if closing this pidfd subsequently reports a failure.
            stopped.add(pid)


def _fixture_retire_adopted(end):
    path = f'/proc/self/task/{os.getpid()}/children'
    retired = 0
    stopped = set()
    first_error = None
    started = verified_empty = False
    try:
        while time.monotonic() < end:
            started = True
            with open(path, 'rb') as stream:
                raw = stream.read(8193)
            if len(raw) > 8192:
                raise AssertionError('fixture descendant set too large')
            children = [int(pid) for pid in raw.split()]
            if not children:
                if time.monotonic() >= end:
                    break
                try:
                    found = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                except ChildProcessError:
                    verified_empty = time.monotonic() < end
                    break
                if found is not None:
                    children = [found.si_pid]
            for pid in children:
                if time.monotonic() >= end:
                    break
                if pid in stopped:
                    continue
                try:
                    _fixture_kill_exact(pid, end, stopped)
                except OSError as error:
                    # A disappearing census entry is expected before proof. A
                    # close failure after proof still belongs to this attempt.
                    if pid in stopped or not isinstance(error, (ProcessLookupError, ChildProcessError)):
                        if first_error is None:
                            first_error = error

            # Signal siblings before polling any of them, using one deadline.
            progress = False
            for pid in tuple(stopped):
                if time.monotonic() >= end:
                    break
                try:
                    waited, _ = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    stopped.remove(pid)
                    progress = True
                except OSError as error:
                    if first_error is None:
                        first_error = error
                else:
                    if waited:
                        stopped.remove(pid)
                        retired += 1
                        progress = True
            remaining = end - time.monotonic()
            if remaining > 0 and not progress:
                time.sleep(min(.005, remaining))
        if not started:
            raise AssertionError('fixture retirement unverified: deadline reached before first descendant census')
        if not verified_empty:
            raise AssertionError(f'fixture descendants did not retire: pending waits {sorted(stopped)}')
    except Exception as outcome:
        if first_error is None:
            raise
        first_error.add_note(f'fixture retirement not verified: {outcome}')
        raise first_error from outcome
    if first_error is not None:
        raise first_error
    return retired

def _fixture_exit_failure(label, error):
    try:
        print(f'{label}: {type(error).__name__}: {error}', *getattr(error,'__notes__',()),
              sep='\n', file=sys.stderr, flush=True)
    except BaseException as log_error:
        error.add_note(f'fixture stderr failed: {type(log_error).__name__}')
    finally:
        os._exit(1)


def _fixture_watch(action, budget, w, cancel_r, actor_mask, stop_fd, ready_fd=None, *, require_startup_exit=False):
    _fixture_adopt_orphans()
    actor=os.fork()
    if actor==0:
        os.close(w)
        os.close(cancel_r)
        if stop_fd is not None:
            os.close(stop_fd)
        try:
            signal.pthread_sigmask(signal.SIG_SETMASK, actor_mask)
            action()
        except BaseException as e:
            _fixture_exit_failure('fixture actor failure', e)
        os._exit(0)
    cancellation_fds=[cancel_r] if stop_fd is None else [cancel_r,stop_fd]
    end=None
    try:
        started=True
        observed_at=time.monotonic()
        actor_end=observed_at+budget
        if ready_fd is not None:
            startup_end=actor_end if require_startup_exit else observed_at+4
            events=_fixture_poll([*cancellation_fds,ready_fd],max(0,startup_end-time.monotonic()))
            started=not any(fd in events for fd in cancellation_fds)
            if started:
                observed_at=time.monotonic()
                if observed_at>=startup_end or not events.get(ready_fd,0) & select.POLLIN:
                    raise AssertionError('fixture descendant not ready within startup budget')
                if not require_startup_exit:
                    actor_end=observed_at+budget
        try:
            status=(_fixture_wait(actor,actor_end,
                                  cancelled=lambda:bool(_fixture_poll(cancellation_fds,0))) if started else None)
        except _FixtureLateExit as late:
            if require_startup_exit:
                raise AssertionError('fixture actor exit observed outside startup budget') from late
            status=late.status
            timeout=True
        else:
            timeout=status is None
        if started and require_startup_exit:
            if status is None: raise AssertionError('fixture actor exit not verified within startup budget')
            if status!=0: raise AssertionError(f'fixture actor exited with status {os.waitstatus_to_exitcode(status)} during startup')
        end=time.monotonic()+3
        if status is None:
            _fixture_kill_exact(actor,end)
            status=_fixture_wait(actor,end)
            if status is None: raise AssertionError('fixture supervisor did not retire')
        count=_fixture_retire_adopted(end)
    except BaseException as error:
        # This subreaper owns the actor and all newly adopted children, including
        # when a wait failed after it had already consumed the actor's status.
        if end is None:
            end=time.monotonic()+3
        try:
            _fixture_retire_adopted(end)
        except BaseException as cleanup_error:
            error.add_note('fixture retirement not verified: '+repr(cleanup_error))
        raise
    outcome=(b'timeout' if timeout else b'pass' if status==0 and count==0 else b'failed')
    os.write(w,outcome+b':'+str(count).encode())
    os._exit(0)

# A missed reporting cutoff must not discard the caller's direct-child wait.
# Entries inherited across fork remain the responsibility of their original caller.
_FIXTURE_RETAINED_OWNER_WAITS = {}


def _fixture_reap_retained_owners():
    """Poll exact retained owners once; this never qualifies their earlier result."""
    caller = os.getpid()
    for key, owner_exit in tuple(_FIXTURE_RETAINED_OWNER_WAITS.items()):
        parent, pid = key
        if parent != caller:
            continue
        if owner_exit:
            del _FIXTURE_RETAINED_OWNER_WAITS[key]
            continue
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
        try:
            try:
                waited, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                # Another explicit wait consumed the status. Do not invent it.
                del _FIXTURE_RETAINED_OWNER_WAITS[key]
            except InterruptedError:
                pass
            else:
                if waited not in (0, pid):
                    raise AssertionError('retained fixture wait returned an unrelated child')
                if waited:
                    owner_exit.append(status)
                    del _FIXTURE_RETAINED_OWNER_WAITS[key]
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)
    return {pid for parent, pid in _FIXTURE_RETAINED_OWNER_WAITS if parent == caller}


def _fixture_drain_retained_owners():
    """Separate test teardown; the original caller's deadline stays unchanged."""
    end = time.monotonic() + 3
    while pending := _fixture_reap_retained_owners():
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f'fixture owner waits remain retained after teardown: {sorted(pending)}')
        time.sleep(min(.01, remaining))


def _run_fixture_watchdog(action, *, budget=24, stop_fd=None, ready_fd=None, require_startup_exit=False):
    if require_startup_exit and ready_fd is None:
        raise ValueError('actor exit startup check requires descendant readiness')
    if signal.getsignal(signal.SIGCHLD)==signal.SIG_IGN:
        raise AssertionError('fixture watchdog cannot wait for its owner while the caller ignores SIGCHLD')
    if len(os.listdir('/proc/self/task'))!=1: raise AssertionError('fixture watchdog needs a single caller thread')
    _fixture_reap_retained_owners()
    owned = ()
    previous_mask = None
    try:
        r,w=os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
        owned = (r, w)
        cancel_r,cancel_w=os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
        owned = (r, w, cancel_r, cancel_w)
        # Block foreground SIGINT before fork so the watchdog can retire on EOF.
        previous_mask=signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
        pid=os.fork()
    except BaseException as error:
        for fd in owned:
            try:
                os.close(fd)
            except BaseException as close_error:
                error.add_note(f'fixture setup close of fd {fd}: {type(close_error).__name__}')
        if previous_mask is not None:
            try:
                signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
            except BaseException as mask_error:
                error.add_note('fixture setup mask restoration: '+type(mask_error).__name__)
        raise
    observation_budget=budget+(4 if ready_fd is not None and not require_startup_exit else 0)
    if pid==0:
        exitcode=0
        try:
            with ExitStack() as inherited:
                _fixture_own_close(inherited,lambda:os.close(cancel_w),'fixture inherited cancellation writer close')
                os.close(r)
            # Only the caller holds the cancellation writer.
            try:
                _fixture_own_terminal_probe(
                    lambda: _fixture_watch(action,budget,w,cancel_r,previous_mask,stop_fd,ready_fd,
                                           require_startup_exit=require_startup_exit),
                    budget=observation_budget+4, cancel_fd=cancel_r)
            except SystemExit as exit_status:
                exitcode=_FIXTURE_ESCALATION_REAPED if exit_status.code==_FIXTURE_ESCALATION_REAPED else 1
        except BaseException as error:
            _fixture_exit_failure('fixture watchdog refusal', error)
        os._exit(exitcode)

    def close_writer():
        nonlocal cancel_w
        if cancel_w is not None:
            writer,cancel_w=cancel_w,None
            os.close(writer)

    with ExitStack() as caller:
        _fixture_own_close(caller,close_writer,'fixture cancellation writer close')
        _fixture_own_close(caller,lambda:os.close(r),'fixture result reader close')
        owner_exit=[]
        # SIGINT is still blocked from before fork. Keep the exact owner in
        # custody before any mask restoration or interruptible reporting.
        owner_key=(os.getpid(),pid)
        _FIXTURE_RETAINED_OWNER_WAITS[owner_key]=owner_exit
        inherited=[cancel_r,w]
        mask_restored=False
        end=None
        try:
            while inherited:
                os.close(inherited.pop())
            # A pending SIGINT can be delivered here; this is already inside
            # the cancellation path that closes the pipe and waits for cleanup.
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
            mask_restored=True
            end=time.monotonic()+observation_budget+5
            if not _fixture_poll([r],observation_budget+4):
                raise AssertionError('fixture watchdog not responding')
            raw=os.read(r,128)
            status=_fixture_wait(pid,end,owner_exit=owner_exit)
            if status!=0 or not raw: raise AssertionError('fixture watchdog failed')
            label,count=raw.decode().split(':',1)
            return label,int(count)
        except BaseException as error:
            # Announce the caller's clock before EOF so scheduling delays cannot
            # give the owner a fresh five seconds. Abrupt caller exit still sends EOF.
            cancel_start=None
            try:
                cancel_start=_fixture_cleanup_time()
                if cancel_start is None:
                    error.add_note('fixture watchdog cleanup clock unavailable')
                else:
                    os.write(cancel_w,struct.pack('!d',cancel_start))
            except BaseException as notify_error:
                error.add_note('fixture cancellation timestamp not sent: '+repr(notify_error))
            # The first refusal starts the cutoff before any remaining setup cleanup.
            while inherited:
                try: os.close(inherited.pop())
                except BaseException as close_error:
                    error.add_note('fixture inherited endpoint close: '+type(close_error).__name__)
            if not mask_restored:
                try: signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
                except BaseException as mask_error:
                    error.add_note('fixture caller signal mask restoration unverified: '+type(mask_error).__name__)
            try:
                close_writer()
            except BaseException as close_error:
                error.add_note('fixture cancellation writer close: '+repr(close_error))
            status=None
            if not owner_exit:
                try:
                    status=_fixture_finish_owner(pid,cancel_start+5,owner_exit) if cancel_start is not None else None
                    if status is None and owner_exit:
                        error.add_note('fixture watchdog owner exit '+str(os.waitstatus_to_exitcode(owner_exit[0]))+
                                       ' collected without timely retirement confirmation')
                    elif status is None:
                        error.add_note('fixture watchdog retirement not verified')
                    elif os.waitstatus_to_exitcode(status)==_FIXTURE_ESCALATION_REAPED:
                        error.add_note('fixture owner confirmed descendant retirement after escalation')
                    elif status!=0:
                        error.add_note('fixture owner cleanup exited with status '+str(os.waitstatus_to_exitcode(status)))
                except BaseException as cleanup_error:
                    error.add_note('fixture watchdog cleanup: '+type(cleanup_error).__name__)
            elif isinstance(error,KeyboardInterrupt):
                error.add_note('fixture watchdog owner exit '+str(os.waitstatus_to_exitcode(owner_exit[0]))+' already collected')
                if end is not None and cancel_start is not None and cancel_start<end:
                    status=owner_exit[0]
            if isinstance(error,KeyboardInterrupt) and status is not None:
                error.fixture_watchdog_owner_exitcode=os.waitstatus_to_exitcode(status)
            raise
        finally:
            if owner_exit:
                # Only a recorded consuming wait releases this owner. An
                # uncollected owner remains for separate nonblocking teardown.
                _FIXTURE_RETAINED_OWNER_WAITS.pop(owner_key,None)


def _fixture_own_terminal_probe(action, *, budget=20, cancel_fd=None):
    # This dedicated process has no children outside its fixture. A failed
    # wrapper or watchdog and even setsid descendants remain in its custody.
    _fixture_adopt_orphans()
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
    escalation = False

    def request_escalation(signum, frame):
        nonlocal escalation
        escalation = True

    previous_term = signal.signal(signal.SIGTERM, request_escalation)
    wrapper = os.fork()
    if wrapper == 0:
        try:
            signal.signal(signal.SIGTERM, previous_term)
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
            action()
        except BaseException as error:
            _fixture_exit_failure('fixture wrapper failed', error)
        os._exit(0)
    cooperative_cutoff = None
    def stop_waiting():
        nonlocal cooperative_cutoff
        if escalation:
            return True
        if cancel_fd is not None and cooperative_cutoff is None and _fixture_poll([cancel_fd],0):
            stamp=os.read(cancel_fd,8)
            cancel_start=struct.unpack('!d',stamp)[0] if stamp else time.monotonic()
            cooperative_cutoff=cancel_start+3
        return cooperative_cutoff is not None and time.monotonic() >= cooperative_cutoff
    try:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
        try:
            status = _fixture_wait(wrapper, time.monotonic() + budget, cancelled=stop_waiting)
        except _FixtureLateExit:
            status = None
    finally:
        end = time.monotonic() + 3
        if cooperative_cutoff is not None:
            # Leave the caller 250 ms to receive and reap the owner's status.
            end = min(end,cooperative_cutoff+1.75)
        try:
            recovered = _fixture_retire_adopted(end)
        except Exception as refusal:
            if cooperative_cutoff is not None and time.monotonic() >= end:
                # The caller keeps its original deadline. This separate owner
                # retains its tree for one last bounded census and retirement.
                try:
                    _fixture_retire_adopted(time.monotonic() + 3)
                except BaseException as cleanup_error:
                    refusal.add_note(f'late fixture cleanup unverified: {cleanup_error!r}')
            raise
        if cooperative_cutoff is not None and time.monotonic() >= end:
            raise AssertionError('fixture retirement confirmed after its reporting cutoff')
    if escalation or (cooperative_cutoff is not None and status is None):
        # Distinguish verified forced retirement from an ordinary SIGINT pass.
        raise SystemExit(_FIXTURE_ESCALATION_REAPED)
    if status != 0 or recovered:
        raise AssertionError(f"fixture wrapper status {status}, reaped {recovered} during escalation")


def _fixture_terminal_sigint_probe(stop_fd,identity_fd):
    # This isolated wrapper must receive the terminal interrupt even when
    # the invoking runner ignored or blocked SIGINT.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})
    def stall():
        if os.fork()==0:
            os.setsid()
            with socket.socket(fileno=identity_fd) as identity:
                pin=os.pidfd_open(os.getpid())
                try:
                    if socket.send_fds(identity,[b'P'],[pin])!=1:
                        raise RuntimeError("detached fixture pidfd handoff failed")
                finally:
                    os.close(pin)
            time.sleep(10)
            os._exit(0)
        time.sleep(10)
    try:
        outcome,_=_run_fixture_watchdog(stall,budget=8,stop_fd=stop_fd)
        if outcome=='timeout' and _fixture_poll([stop_fd],0):
            return  # The outer test requested and waited for watchdog cleanup.
    except KeyboardInterrupt as error:
        if getattr(error,'fixture_watchdog_owner_exitcode',None)==0:
            try: os.waitpid(-1,os.WNOHANG)
            except ChildProcessError: return
            except BaseException as check_error:
                error.add_note('fixture child check failed: '+repr(check_error))
            else:
                error.add_note('watchdog was not reaped')
        else:
            error.add_note('normal watchdog owner exit not confirmed')
        raise
    raise RuntimeError("foreground interrupt was not propagated")


def _fixture_own_close(stack,close,label):
    def on_exit(exc_type,error,traceback):
        try: close()
        except BaseException as cleanup_error:
            if error is None:
                raise
            error.add_note(label+": "+type(cleanup_error).__name__)
    stack.push(on_exit)


_FIXTURE_ESCALATION_REAPED = 75


def _retire_fixture_probe(run,request_stop,child_pin,error):
    try:
        request_stop()
    except BaseException as cleanup_error:
        error.add_note("fixture cancellation pipe: "+type(cleanup_error).__name__)
    status = None
    try:
        status=run.wait(timeout=6)
    except BaseException as cleanup_error:
        error.add_note("fixture watchdog retirement not verified: "+type(cleanup_error).__name__)
        # The isolated subreaper handles SIGTERM and waits for its whole tree.
        try:
            run.terminate()
            status=run.wait(timeout=5)
        except BaseException as wrapper_error:
            error.add_note("fixture owner retirement not verified: "+type(wrapper_error).__name__)
    if status == _FIXTURE_ESCALATION_REAPED:
        error.add_note("fixture owner confirmed descendant retirement after escalation")
    elif status is not None and status != 0:
        error.add_note("fixture wrapper cleanup exited with status "+str(status))
    if child_pin is not None:
        if status == 0:
            try:
                if _fixture_poll([child_pin], 0).get(child_pin, 0) & select.POLLIN:
                    return
            except BaseException as cleanup_error:
                error.add_note("detached fixture initial poll: "+type(cleanup_error).__name__)
        try:
            try: signal.pidfd_send_signal(child_pin,signal.SIGKILL)
            except ProcessLookupError: pass
            if not _fixture_poll([child_pin],3).get(child_pin,0) & select.POLLIN:
                error.add_note("detached fixture exit not verified within cleanup budget")
        except BaseException as cleanup_error:
            error.add_note("detached fixture exit not verified: "+type(cleanup_error).__name__)


class FixtureWatchdogContractTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(_fixture_drain_retained_owners)

    def test_retained_owner_waits_are_nonblocking_exact_and_consumed_once(self):
        caller, owner, inherited = os.getpid(), 51001, 51002
        owner_exit = []
        inherited_exit = []
        key = (caller, owner)
        inherited_key = (caller + 1, inherited)
        with patch.dict(_FIXTURE_RETAINED_OWNER_WAITS,
                        {key: owner_exit, inherited_key: inherited_exit}, clear=True), \
                patch.object(signal, 'pthread_sigmask', return_value=set()), \
                patch.object(os, 'waitpid', side_effect=[(0, 0), InterruptedError(),
                                                        (owner, _FIXTURE_ESCALATION_REAPED << 8)]) as wait:
            self.assertEqual(_fixture_reap_retained_owners(), {owner})
            self.assertEqual(owner_exit, [])
            self.assertEqual(_fixture_reap_retained_owners(), {owner})
            self.assertEqual(_fixture_reap_retained_owners(), set())
            self.assertEqual(owner_exit, [_FIXTURE_ESCALATION_REAPED << 8])
            self.assertEqual(_fixture_reap_retained_owners(), set())
            self.assertEqual([call.args for call in wait.call_args_list], [(owner, os.WNOHANG)] * 3)
            self.assertEqual(_FIXTURE_RETAINED_OWNER_WAITS, {inherited_key: inherited_exit})

        for already_consumed in (False, True):
            with self.subTest(already_consumed=already_consumed), \
                    patch.dict(_FIXTURE_RETAINED_OWNER_WAITS,
                               {key: [0] if already_consumed else []}, clear=True), \
                    patch.object(os, 'waitpid', side_effect=ChildProcessError()) as wait:
                self.assertEqual(_fixture_reap_retained_owners(), set())
                self.assertEqual(wait.call_count, int(not already_consumed))

    def test_watchdog_retains_late_direct_owner_until_separate_teardown(self):
        caller = os.getpid()
        read_gate, release_gate = os.pipe2(os.O_CLOEXEC)
        owner_pids = []
        primary = KeyboardInterrupt('caller cancellation before owner retirement')
        real_fork, real_clock = os.fork, time.monotonic
        sibling = os.fork()
        if sibling == 0:
            os._exit(37)

        def capture_fork():
            pid = real_fork()
            if pid and os.getpid() == caller:
                owner_pids.append(pid)
            return pid

        def hold_owner(*args, **kwargs):
            if os.read(read_gate, 1) != b'R':
                raise AssertionError('owner release missing')
            raise SystemExit(_FIXTURE_ESCALATION_REAPED)

        try:
            # Keep an unrelated direct child's status waitable throughout.
            sibling_exit = os.waitid(os.P_PID, sibling, os.WEXITED | os.WNOWAIT)
            self.assertEqual((sibling_exit.si_pid, sibling_exit.si_status), (sibling, 37))
            started = real_clock()
            with patch.object(os, 'fork', new=capture_fork), \
                    patch(__name__+'._fixture_own_terminal_probe', new=hold_owner), \
                    patch(__name__+'._fixture_poll', side_effect=primary), \
                    patch(__name__+'._fixture_cleanup_time', side_effect=lambda: real_clock()-5), \
                    self.assertRaises(KeyboardInterrupt) as caught:
                _run_fixture_watchdog(lambda: None)
            self.assertIs(caught.exception, primary)
            self.assertLess(real_clock()-started, 2, 'caller extended its expired cleanup cutoff')
            self.assertEqual(len(owner_pids), 1)
            key = (caller, owner_pids[0])
            self.assertIn(key, _FIXTURE_RETAINED_OWNER_WAITS)
            owner_exit = _FIXTURE_RETAINED_OWNER_WAITS[key]
            self.assertEqual(owner_exit, [])
            self.assertEqual(_fixture_reap_retained_owners(), {owner_pids[0]})
            self.assertIn('fixture watchdog retirement not verified', primary.__notes__)
            self.assertFalse(hasattr(primary, 'fixture_watchdog_owner_exitcode'))
            os.write(release_gate, b'R')
            _fixture_drain_retained_owners()
            self.assertNotIn(key, _FIXTURE_RETAINED_OWNER_WAITS)
            self.assertEqual(owner_exit, [_FIXTURE_ESCALATION_REAPED << 8])
            with self.assertRaises(ChildProcessError):
                os.waitpid(owner_pids[0], os.WNOHANG)
            self.assertEqual(os.waitpid(sibling, os.WNOHANG), (sibling, 37 << 8))
            sibling = None
            # Later housekeeping cannot upgrade the already-delivered outcome.
            self.assertFalse(hasattr(primary, 'fixture_watchdog_owner_exitcode'))
            self.assertNotIn('fixture owner confirmed descendant retirement after escalation', primary.__notes__)
        finally:
            try:
                os.write(release_gate, b'R')
            except OSError:
                pass
            os.close(release_gate)
            os.close(read_gate)
            _fixture_drain_retained_owners()
            if sibling is not None:
                os.waitpid(sibling, os.WNOHANG)

    def test_watchdog_second_interrupt_keeps_owner_custody_before_report(self):
        owner, sibling = 51001, 51002
        key, sibling_key = (os.getpid(), owner), (os.getpid(), sibling)
        sibling_exit, custody_at_interrupt, cutoffs = [], [], []
        second = KeyboardInterrupt('second terminal interrupt during late-owner reporting')

        class InitialCancellation(KeyboardInterrupt):
            def add_note(error, note):
                if note == 'fixture watchdog retirement not verified':
                    custody_at_interrupt.append(key in _FIXTURE_RETAINED_OWNER_WAITS)
                    raise second
                super().add_note(note)

        first = InitialCancellation('original caller cancellation')

        def finish(pid, end, owner_exit):
            self.assertEqual((pid, end, owner_exit), (owner, 105., []))
            cutoffs.append(end)
            return None

        with ExitStack() as mocks:
            mocks.enter_context(patch.dict(_FIXTURE_RETAINED_OWNER_WAITS,
                                           {sibling_key: sibling_exit}, clear=True))
            mocks.enter_context(patch(__name__+'._fixture_reap_retained_owners', return_value={sibling}))
            mocks.enter_context(patch.object(signal, 'getsignal', return_value=signal.SIG_DFL))
            mocks.enter_context(patch.object(signal, 'pthread_sigmask', return_value=set()))
            mocks.enter_context(patch.object(os, 'listdir', return_value=['one thread']))
            mocks.enter_context(patch.object(os, 'pipe2', side_effect=[(3, 4), (5, 6)]))
            mocks.enter_context(patch.object(os, 'fork', return_value=owner))
            mocks.enter_context(patch.object(os, 'close'))
            mocks.enter_context(patch.object(os, 'write', side_effect=lambda fd, data: len(data)))
            mocks.enter_context(patch.object(time, 'monotonic', return_value=105.))
            mocks.enter_context(patch(__name__+'._fixture_cleanup_time', return_value=100.))
            mocks.enter_context(patch(__name__+'._fixture_poll', side_effect=first))
            mocks.enter_context(patch(__name__+'._fixture_finish_owner', side_effect=finish))
            with self.assertRaises(InitialCancellation) as caught:
                _run_fixture_watchdog(lambda: self.fail('constructed owner must not run'))
            self.assertIs(caught.exception, first)
            self.assertEqual(custody_at_interrupt, [True])
            self.assertEqual(cutoffs, [105.], 'the second interrupt cannot extend the reporting cutoff')
            self.assertEqual(first.__notes__, ['fixture watchdog cleanup: KeyboardInterrupt'])
            self.assertFalse(hasattr(first, 'fixture_watchdog_owner_exitcode'))
            owner_exit = _FIXTURE_RETAINED_OWNER_WAITS.pop(key)
            self.assertEqual(owner_exit, [])
            self.assertEqual(_FIXTURE_RETAINED_OWNER_WAITS, {sibling_key: sibling_exit})

        # A separate exact, nonblocking wait records the late owner once and
        # leaves an inherited sibling entry untouched.
        inherited_key = (os.getpid() + 1, sibling)
        with patch.dict(_FIXTURE_RETAINED_OWNER_WAITS,
                        {key: owner_exit, inherited_key: sibling_exit}, clear=True), \
                patch.object(signal, 'pthread_sigmask', return_value=set()), \
                patch.object(os, 'waitpid', return_value=(owner, 0)) as wait:
            self.assertEqual(_fixture_reap_retained_owners(), set())
            self.assertEqual(_fixture_reap_retained_owners(), set())
            wait.assert_called_once_with(owner, os.WNOHANG)
            self.assertEqual(owner_exit, [0])
            self.assertEqual(_FIXTURE_RETAINED_OWNER_WAITS, {inherited_key: sibling_exit})

    def test_watchdog_child_setup_refusal_exits_after_closing_owned_ends(self):
        class ChildExit(BaseException):
            pass

        for faults, log_fails in (((),False), ((3,),False), ((6,),False), ((3,6),False), ((3,6),True)):
            with self.subTest(faults=faults, log_fails=log_fails), ExitStack() as mocks:
                errors={3:OSError('result reader close'),6:InterruptedError('writer close')}
                closed=[]
                def close(fd):
                    closed.append(fd)
                    if fd in faults: raise errors[fd]
                stream=io.StringIO()
                mocks.enter_context(patch.object(sys,'stderr',stream))
                if log_fails:
                    mocks.enter_context(patch.object(stream,'flush',side_effect=BrokenPipeError()))
                mocks.enter_context(patch.object(signal,'getsignal',return_value=signal.SIG_DFL))
                mocks.enter_context(patch.object(signal,'pthread_sigmask',return_value=set()))
                mocks.enter_context(patch.object(os,'listdir',return_value=['one thread']))
                mocks.enter_context(patch.object(os,'pipe2',side_effect=[(3,4),(5,6)]))
                mocks.enter_context(patch.object(os,'fork',return_value=0))
                mocks.enter_context(patch.object(os,'close',side_effect=close))
                owner=mocks.enter_context(patch(__name__+'._fixture_own_terminal_probe'))
                leave=mocks.enter_context(patch.object(os,'_exit',side_effect=ChildExit()))
                with self.assertRaises(BaseException) as stopped:
                    _run_fixture_watchdog(lambda:None)
                self.assertIsInstance(stopped.exception,ChildExit)
                leave.assert_called_once_with(1 if faults else 0)
                self.assertEqual(closed,[3,6])
                self.assertEqual(owner.call_count,int(not faults))
                if faults:
                    primary=errors[faults[0]]
                    self.assertEqual(stream.getvalue().splitlines()[0],
                                     f'fixture watchdog refusal: {type(primary).__name__}: {primary}')
                    notes=['fixture inherited cancellation writer close: InterruptedError'] if len(faults)==2 else []
                    self.assertEqual(stream.getvalue().splitlines()[1:],notes)
                    if log_fails: notes.append('fixture stderr failed: BrokenPipeError')
                    self.assertEqual(getattr(primary,'__notes__',[]),notes)

    def test_watchdog_parent_setup_refusal_restores_mask_and_bounds_owner_wait(self):
        for stage in ('second pipe', 'mask', 'fork'):
            with self.subTest(before_owner=stage), ExitStack() as mocks:
                failure = OSError(stage)
                previous = {signal.SIGTERM}
                pipes = [(3, 4), failure if stage == 'second pipe' else (5, 6)]
                mocks.enter_context(patch.object(signal, 'getsignal', return_value=signal.SIG_DFL))
                mocks.enter_context(patch.object(os, 'listdir', return_value=['one thread']))
                mocks.enter_context(patch.object(os, 'pipe2', side_effect=pipes))
                mask = mocks.enter_context(patch.object(signal, 'pthread_sigmask',
                    side_effect=[failure] if stage == 'mask' else [previous, KeyboardInterrupt()]))
                fork = mocks.enter_context(patch.object(os, 'fork', side_effect=failure))
                close = mocks.enter_context(patch.object(os, 'close'))
                expected = [3, 4] if stage == 'second pipe' else [3, 4, 5, 6]
                close.side_effect = [InterruptedError()] + [None] * (len(expected) - 1)
                with self.assertRaises(OSError) as caught:
                    _run_fixture_watchdog(lambda: self.fail('owner was never created'))
                self.assertIs(caught.exception, failure)
                self.assertEqual([c.args[0] for c in close.call_args_list], expected)
                expected_mask = [] if stage == 'second pipe' else [(signal.SIG_BLOCK, {signal.SIGINT})]
                notes = ['fixture setup close of fd 3: InterruptedError']
                if stage == 'fork':
                    expected_mask.append((signal.SIG_SETMASK, previous))
                    notes.append('fixture setup mask restoration: KeyboardInterrupt')
                self.assertEqual([c.args for c in mask.call_args_list], expected_mask)
                self.assertEqual(failure.__notes__, notes)
                self.assertEqual(fork.call_count, int(stage == 'fork'))

        owner=51001
        for case in ('healthy','second close','both closes and cancellation','cutoff in cleanup'):
            with self.subTest(case=case), ExitStack() as mocks:
                mocks.enter_context(patch.dict(_FIXTURE_RETAINED_OWNER_WAITS, clear=True))
                first=OSError('parent setup close')
                initial={signal.SIGTERM}
                mask=set(initial)
                now=100.0
                closed,stamps,waits=[],[],[]
                def setmask(how,signals):
                    nonlocal mask
                    previous=mask
                    mask=mask|signals if how==signal.SIG_BLOCK else set(signals)
                    if case=='both closes and cancellation' and closed==[4,5] and how==signal.SIG_SETMASK:
                        raise KeyboardInterrupt('delivered on unmask')
                    return previous
                def close(fd):
                    nonlocal now
                    closed.append(fd)
                    if case!='healthy' and fd==(5 if case=='second close' else 4): raise first
                    if fd==5 and case=='both closes and cancellation': raise PermissionError('inherited close')
                    if fd==5 and case=='cutoff in cleanup': now=105.
                    if case=='both closes and cancellation' and fd in (3,6): raise OSError('endpoint close')
                def write(fd,payload):
                    self.assertEqual(fd,6)
                    stamps.append(struct.unpack('!d',payload)[0])
                    return len(payload)
                def waitpid(pid,mode):
                    self.assertEqual((pid,mode),(owner,os.WNOHANG))
                    self.assertLess(now,105.)
                    waits.append(pid)
                    return pid,0
                mocks.enter_context(patch.object(signal,'getsignal',return_value=signal.SIG_DFL))
                mocks.enter_context(patch.object(signal,'pthread_sigmask',side_effect=setmask))
                mocks.enter_context(patch.object(os,'listdir',return_value=['one thread']))
                mocks.enter_context(patch.object(os,'pipe2',side_effect=[(3,4),(5,6)]))
                mocks.enter_context(patch.object(os,'fork',return_value=owner))
                mocks.enter_context(patch.object(os,'close',side_effect=close))
                mocks.enter_context(patch.object(os,'write',side_effect=write))
                mocks.enter_context(patch.object(os,'read',return_value=b'pass:0'))
                mocks.enter_context(patch.object(os,'waitpid',side_effect=waitpid))
                mocks.enter_context(patch.object(time,'monotonic',side_effect=lambda:now))
                poll=mocks.enter_context(patch(__name__+'._fixture_poll',return_value={3:select.POLLIN}))
                if case=='healthy':
                    self.assertEqual(_run_fixture_watchdog(lambda:None),('pass',0))
                else:
                    with self.assertRaises(BaseException) as stopped:
                        _run_fixture_watchdog(lambda:None)
                    self.assertIs(stopped.exception,first)
                self.assertEqual(mask,initial)
                self.assertEqual(sorted(closed),[3,4,5,6])
                self.assertEqual(stamps,[] if case=='healthy' else [100.])
                self.assertEqual(waits,[] if case=='cutoff in cleanup' else [owner])
                self.assertEqual(poll.call_count,int(case=='healthy'))
                self.assertEqual(set(_FIXTURE_RETAINED_OWNER_WAITS),
                                 {(os.getpid(), owner)} if case=='cutoff in cleanup' else set())
                notes=getattr(first,'__notes__',[])
                if case=='both closes and cancellation':
                    self.assertEqual(notes,['fixture inherited endpoint close: PermissionError',
                        'fixture caller signal mask restoration unverified: KeyboardInterrupt',
                        "fixture cancellation writer close: OSError('endpoint close')",
                        'fixture result reader close: OSError'])
                elif case=='cutoff in cleanup':
                    self.assertEqual(notes,['fixture watchdog retirement not verified'])
                else:
                    self.assertEqual(notes,[])

    def test_watchdog_readiness_requires_timely_observation(self):
        actor, cancel_fd, ready_fd = 51001, 4, 5
        for observed, cancelled in ((103, False), (104, False), (105, False), (105, True)):
            with self.subTest(observed=observed, cancelled=cancelled):
                now = 100
                def poll(fds, timeout):
                    nonlocal now
                    self.assertEqual((fds, timeout), ([cancel_fd, ready_fd], 4))
                    now = observed
                    events = {ready_fd: select.POLLIN}
                    if cancelled:
                        events[cancel_fd] = select.POLLHUP
                    return events

                refused = observed >= 104 and not cancelled
                with patch.object(os, "fork", return_value=actor), patch.object(time, "monotonic", side_effect=lambda: now), \
                     patch(__name__+"._fixture_adopt_orphans"), patch(__name__+"._fixture_poll", side_effect=poll), \
                     patch(__name__+"._fixture_wait", return_value=0) as wait, patch(__name__+"._fixture_kill_exact") as kill, \
                     patch(__name__+"._fixture_retire_adopted", return_value=0) as retire, \
                     patch.object(os, "write") as report, patch.object(os, "_exit", side_effect=SystemExit(0)), \
                     self.assertRaises(AssertionError if refused else SystemExit) as caught:
                    _fixture_watch(self.fail, 1, 3, cancel_fd, set(), None, ready_fd)
                retire.assert_called_once_with(observed + 3)
                if refused:
                    self.assertIn("not ready within startup budget", str(caught.exception))
                    wait.assert_not_called()
                    kill.assert_not_called()
                    report.assert_not_called()
                elif cancelled:
                    kill.assert_called_once_with(actor,observed+3)
                    wait.assert_called_once_with(actor, observed + 3)
                    report.assert_called_once_with(3, b"timeout:0")
                else:
                    kill.assert_not_called()
                    self.assertEqual(wait.call_args.args, (actor, observed + 1))
                    report.assert_called_once_with(3, b"pass:0")

    def test_watchdog_wait_respects_cutoff_before_poll_and_after_consumption(self):
        actor=51001
        for case,expected in (('on time',b'pass:0'),('sleep reaches cutoff',b'timeout:0'),
                              ('exit consumed at cutoff',b'timeout:0'),('already cancelled',b'timeout:0')):
            with self.subTest(case=case):
                now=10.0
                stopped=[]
                polls=[]
                sleeps=[]
                def waitpid(pid,flags):
                    nonlocal now
                    self.assertEqual((pid,flags),(actor,os.WNOHANG))
                    polls.append((now, bool(stopped)))
                    if case=='sleep reaches cutoff' and len(polls)==1:
                        now=10.997
                        return 0,0
                    if case=='exit consumed at cutoff':
                        now=11.0
                    return pid,0
                def sleep(delay):
                    nonlocal now
                    sleeps.append(delay)
                    now+=delay
                with patch.object(os,'fork',return_value=actor), patch.object(os,'waitpid',side_effect=waitpid), \
                     patch.object(time,'monotonic',side_effect=lambda:now), patch.object(time,'sleep',side_effect=sleep), \
                     patch.dict(globals(),_fixture_adopt_orphans=lambda:None,_fixture_kill_exact=lambda pid,end:stopped.append(pid),
                                _fixture_retire_adopted=lambda _:0,
                                _fixture_poll=lambda *_:{4:select.POLLIN} if case=='already cancelled' else {}), \
                     patch.object(os,'write') as write, patch.object(os,'_exit',side_effect=SystemExit(0)), \
                     self.assertRaises(SystemExit):
                    _fixture_watch(lambda:self.fail('unexpected actor entry'),1,3,4,set(),None)
                write.assert_called_once_with(3,expected)
                if case=='sleep reaches cutoff':
                    self.assertEqual(len(sleeps),1)
                    self.assertAlmostEqual(sleeps[0],.003)
                    self.assertEqual(polls,[(10.0,False),(11.0,True)])
                elif case=='already cancelled':
                    self.assertEqual(polls,[(10.0,True)])
                else:
                    self.assertEqual(polls,[(10.0,False)])
                self.assertEqual(stopped,[actor] if case in ('sleep reaches cutoff','already cancelled') else [])

    def test_empty_adoptee_census_requires_timely_echild_confirmation(self):
        for census_end,wait_end,confirmed in ((.9,.99,True),(1.0,1.0,False),(.9,1.0,False),(.9,1.01,False)):
            with self.subTest(census_end=census_end,wait_end=wait_end):
                now=.8
                class Census(io.BytesIO):
                    name='fixture-children'
                    def read(self,size):
                        nonlocal now
                        now=census_end
                        return b''
                def empty(kind,pid,flags):
                    nonlocal now
                    self.assertEqual((kind,pid,flags),(os.P_ALL,0,os.WEXITED|os.WNOHANG|os.WNOWAIT))
                    now=wait_end
                    raise ChildProcessError
                with patch('builtins.open',side_effect=lambda *_:Census()), \
                     patch.object(time,'monotonic',side_effect=lambda:now), \
                     patch.object(os,'waitid',side_effect=empty) as wait:
                    if confirmed:
                        self.assertEqual(_fixture_retire_adopted(1.0),0)
                    else:
                        with self.assertRaisesRegex(AssertionError,'fixture descendants did not retire'):
                            _fixture_retire_adopted(1.0)
                self.assertEqual(wait.call_count,int(census_end<1.0))

    def test_last_adopted_reap_rechecks_empty_census_in_remaining_budget(self):
        child=51001
        now=.997
        children=[child]
        observations=[]
        def census(path,mode):
            stream=io.BytesIO(' '.join(map(str,children)).encode())
            stream.name=path
            return stream
        def reap(pid,flags):
            self.assertEqual((pid,flags),(child,os.WNOHANG))
            children.remove(pid)
            return pid,0
        def empty(kind,pid,options):
            self.assertEqual((kind,pid,options),(os.P_ALL,0,os.WEXITED|os.WNOHANG|os.WNOWAIT))
            observations.append(now)
            raise ChildProcessError
        def sleep(delay):
            nonlocal now
            now+=delay
        def stop(pid,end,stopped):
            self.assertEqual((pid,end),(child,1.0))
            stopped.add(pid)
        with patch('builtins.open',side_effect=census), patch(__name__+'._fixture_kill_exact',side_effect=stop) as kill, \
             patch.object(os,'waitpid',side_effect=reap), patch.object(os,'waitid',side_effect=empty), \
             patch.object(time,'monotonic',side_effect=lambda:now), patch.object(time,'sleep',side_effect=sleep):
            self.assertEqual(_fixture_retire_adopted(1.0),1)
        self.assertEqual(kill.call_count,1)
        self.assertEqual(observations,[.997])

    def test_fixture_stop_honors_shared_cutoff_during_pinning_and_eligibility(self):
        for route in ('adopted child','cancelled actor'):
            for crossing in ('entry','pidfd open','eligibility','eligibility and close','terminal','timely'):
                with self.subTest(route=route,crossing=crossing), ExitStack() as stack:
                    now,end=100.0,103.0
                    child,pin=51001,88001
                    operations=[]
                    reaped=[]
                    real_stop=_fixture_kill_exact
                    def stop(pid,*cutoff):
                        nonlocal now
                        self.assertEqual(pid,child)
                        if crossing=='entry': now=end
                        return real_stop(pid,*cutoff)
                    def census(path,mode):
                        stream=io.BytesIO(b'' if reaped else str(child).encode())
                        stream.name=path
                        return stream
                    def pidfd_open(pid):
                        nonlocal now
                        self.assertEqual(pid,child)
                        operations.append(('open',now))
                        if crossing=='pidfd open': now=end
                        return pin
                    def observe(kind,target,flags):
                        nonlocal now
                        self.assertEqual(flags,os.WEXITED|os.WNOHANG|os.WNOWAIT)
                        if kind==os.P_ALL:
                            self.assertEqual(target,0)
                            raise ChildProcessError
                        self.assertEqual((kind,target),(os.P_PIDFD,pin))
                        operations.append(('proof',now))
                        if crossing.startswith('eligibility'): now=end
                        return SimpleNamespace(si_pid=child) if crossing=='terminal' else None
                    def close(fd):
                        self.assertEqual(fd,pin)
                        operations.append(('close',now))
                        if crossing=='eligibility and close': raise OSError('pin close failed')
                    def send(fd,sig):
                        self.assertEqual((fd,sig),(pin,signal.SIGKILL))
                        operations.append(('signal',now))
                    def waitpid(pid,flags):
                        self.assertEqual((pid,flags),(child,os.WNOHANG))
                        self.assertFalse(reaped)
                        reaped.append(pid)
                        return pid,0
                    stack.enter_context(patch.object(time,'monotonic',side_effect=lambda:now))
                    stack.enter_context(patch('builtins.open',side_effect=census))
                    stack.enter_context(patch.multiple(os,fork=lambda:child,pidfd_open=pidfd_open,waitid=observe,
                        waitpid=waitpid,close=close))
                    stack.enter_context(patch.object(signal,'pidfd_send_signal',side_effect=send))
                    stack.enter_context(patch.dict(globals(),_fixture_kill_exact=stop,_fixture_adopt_orphans=lambda:None,
                                                   _fixture_poll=lambda *_:{4:select.POLLHUP}))
                    write=stack.enter_context(patch.object(os,'write'))
                    stack.enter_context(patch.object(os,'_exit',side_effect=SystemExit(0)))
                    def retire():
                        if route=='adopted child':
                            return _fixture_retire_adopted(end)
                        return _fixture_watch(self.fail,1,3,4,set(),None,ready_fd=5)
                    timely=crossing in ('terminal','timely')
                    if not timely:
                        with self.assertRaises(AssertionError) as caught:
                            retire()
                        if crossing=='eligibility and close':
                            self.assertIn('fixture stop pidfd close: OSError',caught.exception.__notes__)
                        write.assert_not_called()
                    elif route=='adopted child':
                        self.assertEqual(retire(),1)
                    else:
                        with self.assertRaises(SystemExit): retire()
                        write.assert_called_once_with(3,b'timeout:0')
                    names=[name for name,_ in operations]
                    expected=[] if crossing=='entry' else ['open']
                    if crossing not in ('entry','pidfd open'): expected.append('proof')
                    if crossing=='timely': expected.append('signal')
                    if crossing!='entry': expected.append('close')
                    self.assertEqual(names,expected)
                    self.assertTrue(all(at<end for name,at in operations if name!='close'))
                    self.assertEqual(reaped,[child] if timely else [])

    def test_fixture_signals_only_a_wait_eligible_pinned_child(self):
        pid, fd = 51001, 88001
        for observation in (None, SimpleNamespace(si_pid=pid), ChildProcessError(), ProcessLookupError()):
            with self.subTest(observation=observation), patch.object(time,'monotonic',return_value=1.0), \
                 patch.object(os, 'pidfd_open', return_value=fd), \
                 patch.object(os, 'waitid', return_value=observation) as wait, \
                 patch.object(signal, 'pidfd_send_signal') as send, patch.object(os, 'close') as close:
                if isinstance(observation, OSError):
                    wait.side_effect = observation
                    with self.assertRaises(type(observation)):
                        _fixture_kill_exact(pid,2.0)
                else:
                    _fixture_kill_exact(pid,2.0)
                wait.assert_called_once_with(os.P_PIDFD, fd, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                if observation is None:
                    send.assert_called_once_with(fd, signal.SIGKILL)
                else:
                    send.assert_not_called()
                close.assert_called_once_with(fd)

    def test_adopted_children_are_all_signaled_before_waiting(self):
        first, second = 51001, 51002
        for fail_close, stalled in ((False, False), (False, True), (True, False), (True, True)):
            with self.subTest(fail_close=fail_close, stalled=stalled):
                clock, children, events = [0.0], [first, second], []
                primary = OSError("first child's pidfd close failed")
                wait_errors = [OSError("sibling wait failed once")] if fail_close else []
                pins = {701: first, 702: second}

                def census(path, mode):
                    stream = io.BytesIO(' '.join(map(str, children)).encode())
                    stream.name = path
                    return stream

                def observe(kind, target, flags):
                    self.assertEqual(flags, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                    if kind == os.P_PIDFD:
                        self.assertIn(pins[target], children)
                        return None
                    self.assertEqual((kind, target, children), (os.P_ALL, 0, []))
                    raise ChildProcessError

                def send(fd, sig):
                    self.assertEqual(sig, signal.SIGKILL)
                    events.append(('signal', pins[fd]))

                def close(fd):
                    if fail_close and pins[fd] == first:
                        raise primary

                def wait(pid, flags):
                    self.assertEqual(flags, os.WNOHANG)
                    events.append(('wait', pid))
                    if pid == second and wait_errors:
                        raise wait_errors.pop()
                    if pid == first and (stalled or clock[0] == 0):
                        return 0, 0
                    children.remove(pid)
                    return pid, 0

                def sleep(delay):
                    self.assertGreater(delay, 0)
                    clock[0] += delay

                with patch('builtins.open', side_effect=census), \
                     patch.object(os, 'pidfd_open', side_effect={first: 701, second: 702}.__getitem__), \
                     patch.object(os, 'waitid', side_effect=observe), patch.object(os, 'close', side_effect=close), \
                     patch.object(signal, 'pidfd_send_signal', side_effect=send), patch.object(os, 'waitpid', side_effect=wait), \
                     patch.object(time, 'monotonic', side_effect=lambda: clock[0]), patch.object(time, 'sleep', side_effect=sleep):
                    if fail_close:
                        with self.assertRaises(OSError) as caught:
                            _fixture_retire_adopted(0.025)
                        self.assertIs(caught.exception, primary)
                        notes = getattr(primary, '__notes__', [])
                        if stalled:
                            self.assertTrue(any(f'pending waits [{first}]' in note for note in notes))
                        else:
                            self.assertEqual(notes, [])
                    elif stalled:
                        with self.assertRaisesRegex(AssertionError, 'fixture descendants did not retire'):
                            _fixture_retire_adopted(0.025)
                    else:
                        self.assertEqual(_fixture_retire_adopted(0.025), 2)
                signals = [('signal', first), ('signal', second)]
                self.assertEqual(events[:2], signals)
                self.assertEqual([event for event in events if event[0] == 'signal'], signals)
                self.assertEqual({pid for operation, pid in events if operation == 'wait'}, {first, second})
                self.assertEqual(children, [first] if stalled else [])

    def test_fallback_confirms_exit_on_received_pidfd(self):
        pin = 88001
        for events in ({pin: select.POLLIN}, {}, OSError('poll failed')):
            with self.subTest(events=events):
                primary = AssertionError('original fixture refusal')
                run = SimpleNamespace(wait=lambda *, timeout: 1)
                def poll(fds, timeout):
                    self.assertEqual(fds, [pin])
                    self.assertGreater(timeout, 0)
                    self.assertLessEqual(timeout, 3)
                    if isinstance(events, OSError):
                        raise events
                    return events
                with patch.object(signal, 'pidfd_send_signal') as send, \
                     patch(__name__+'._fixture_poll', side_effect=poll) as observed:
                    _retire_fixture_probe(run, lambda: None, pin, primary)
                send.assert_called_once_with(pin, signal.SIGKILL)
                observed.assert_called_once()
                notes = primary.__notes__
                self.assertIn('fixture wrapper cleanup exited with status 1', notes)
                self.assertEqual(any('detached fixture exit not verified' in note for note in notes),
                                 events != {pin: select.POLLIN})

    def test_leak_watchdog_uses_descendant_readiness(self):
        def inspect(action, *, budget, ready_fd=None, require_startup_exit=False):
            self.assertIsNotNone(ready_fd, 'leak watchdog started without a descendant readiness descriptor')
            self.assertTrue(require_startup_exit)
            self.assertEqual(budget, 4)
            self.assertFalse(_fixture_poll([ready_fd], 0))
            # Only the descendant publishes readiness, after its successful fork.
            with patch.object(os, 'fork', return_value=51002):
                action()
            self.assertFalse(_fixture_poll([ready_fd], 0))
            with patch.object(os, 'fork', return_value=0), patch.object(time, 'sleep'), \
                 patch.object(os, '_exit', side_effect=SystemExit(0)), self.assertRaises(SystemExit):
                action()
            self.assertTrue(_fixture_poll([ready_fd], 0).get(ready_fd, 0) & select.POLLIN)
            return 'failed', 1

        with patch(__name__+'._run_fixture_watchdog', side_effect=inspect):
            self.test_fixture_watchdog_does_not_credit_recovered_leak()

    def test_recovered_leak_requires_successful_actor_exit_in_shared_startup_window(self):
        actor=51001
        for case in ('actor already exited','descendant ready first','nonzero actor','exit at cutoff','still running'):
            with self.subTest(case=case):
                observed=[]
                consumed=[]
                cleanup_cutoffs=[]
                def inspect(action,*,budget,ready_fd,require_startup_exit=False):
                    now=100.0
                    def poll(fds,timeout):
                        nonlocal now
                        if ready_fd in fds:
                            observed.append('descendant')
                            now=101.0
                            return {ready_fd:select.POLLIN}
                        return {}
                    def waitpid(pid,flags):
                        nonlocal now
                        self.assertEqual((pid,flags),(actor,os.WNOHANG))
                        self.assertNotIn('wait',observed,'startup attempted another actor wait')
                        observed.append('wait')
                        if case=='still running':
                            now=104.0
                            return 0,0
                        if case=='descendant ready first': now=103.25
                        if case=='exit at cutoff': now=104.0
                        status=7 << 8 if case=='nonzero actor' else 0
                        consumed.append(status)
                        return pid,status
                    def retire(end):
                        cleanup_cutoffs.append(end)
                        return 1
                    options={'require_startup_exit':True} if require_startup_exit else {}
                    with patch.object(os,'fork',return_value=actor), patch.object(os,'waitpid',side_effect=waitpid), \
                         patch.object(time,'monotonic',side_effect=lambda:now), \
                         patch.dict(globals(),_fixture_adopt_orphans=lambda:None,_fixture_poll=poll,
                                    _fixture_retire_adopted=retire), \
                         patch(__name__+'._fixture_kill_exact') as stop, patch.object(os,'write') as write, \
                         patch.object(os,'_exit',side_effect=SystemExit(0)):
                        try:
                            _fixture_watch(action,budget,ready_fd+1,ready_fd+2,set(),None,ready_fd,**options)
                        except SystemExit as finished:
                            self.assertEqual(finished.code,0)
                            label,count=write.call_args.args[1].decode().split(':')
                            return label,int(count)
                        finally:
                            if consumed: stop.assert_not_called()
                with patch(__name__+'._run_fixture_watchdog',new=inspect):
                    if case in ('actor already exited','descendant ready first'):
                        self.test_fixture_watchdog_does_not_credit_recovered_leak()
                    elif case=='nonzero actor':
                        with self.assertRaisesRegex(AssertionError,'actor exited with status 7'):
                            self.test_fixture_watchdog_does_not_credit_recovered_leak()
                    elif case=='exit at cutoff':
                        with self.assertRaisesRegex(AssertionError,'exit observed outside startup budget') as caught:
                            self.test_fixture_watchdog_does_not_credit_recovered_leak()
                        self.assertIsInstance(caught.exception.__cause__,_FixtureLateExit)
                        self.assertEqual(caught.exception.__cause__.status,0)
                    else:
                        with self.assertRaisesRegex(AssertionError,'exit not verified within startup budget'):
                            self.test_fixture_watchdog_does_not_credit_recovered_leak()
                self.assertEqual(observed,['descendant','wait'])
                self.assertEqual(len(cleanup_cutoffs),1)
                self.assertEqual(len(consumed),int(case!='still running'))

    def test_zero_status_fallback_checks_received_pidfd(self):
        pin = 88001
        for already_exited in (False, True):
            with self.subTest(already_exited=already_exited):
                primary = RuntimeError("wrapper communication failed")
                polls = []
                def poll(fds, timeout):
                    self.assertEqual(fds, [pin])
                    polls.append(timeout)
                    return {pin: select.POLLIN} if already_exited or timeout else {}
                run = SimpleNamespace(wait=lambda *, timeout: 0)
                with patch.dict(globals(), _fixture_poll=poll), patch.object(signal, 'pidfd_send_signal') as send:
                    _retire_fixture_probe(run, lambda: None, pin, primary)
                self.assertEqual(polls, [0] if already_exited else [0, 3])
                if already_exited:
                    send.assert_not_called()
                else:
                    send.assert_called_once_with(pin, signal.SIGKILL)
                self.assertFalse(getattr(primary, '__notes__', []))

    def test_stalled_watchdog_escalation_reaps_descendants_before_pidfd_handoff(self):
        # The independent observer gets pins for verification. The cleanup path
        # has no child pin and the synthetic watchdog never services its stop pipe.
        code = """
import os, runpy, signal, socket, sys, time
fixtures = runpy.run_path(sys.argv[1])
def wrapper():
    if signal.SIGTERM not in signal.pthread_sigmask(signal.SIG_BLOCK, set()):
        raise RuntimeError("wrapper lost its inherited SIGTERM mask")
    if signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
        raise RuntimeError("wrapper inherited automatic reaping")
    with socket.socket(fileno=int(sys.argv[2])) as reporter:
        def announce(role):
            pin = os.pidfd_open(os.getpid())
            try:
                socket.send_fds(reporter, [role], [pin])
            finally:
                os.close(pin)
        announce(b'wrapper')
        if os.fork() == 0:
            fixtures['_fixture_adopt_orphans']()
            announce(b'watchdog')
            if os.fork() == 0:
                announce(b'actor')
                if os.fork() == 0:
                    os.setsid()
                    announce(b'detached')
        time.sleep(24)
# Older fixtures launched the wrapper directly. Exercise that actual topology
# if the independent owner is absent; the outer test watchdog retains custody.
signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
if '_fixture_own_terminal_probe' in fixtures:
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    fixtures['_fixture_own_terminal_probe'](wrapper)
else:
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    wrapper()
"""
        def drive():
            primary = AssertionError("child identity unavailable")
            with ExitStack() as owned:
                receiver, sender = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                owned.callback(receiver.close)
                owned.callback(sender.close)
                stop_r, stop_w = os.pipe2(os.O_CLOEXEC)
                owned.callback(os.close, stop_r)
                stop = owned.enter_context(os.fdopen(stop_w, 'wb'))
                run = subprocess.Popen([sys.executable, *("-O",)*sys.flags.optimize, "-B", "-c", code,
                                        __file__, str(sender.fileno())], pass_fds=(sender.fileno(), stop_r),
                                       start_new_session=True)
                sender.close()
                pins = {}
                try:
                    end = time.monotonic() + 4
                    while len(pins) < 4:
                        self.assertTrue(_fixture_poll([receiver.fileno()], end - time.monotonic()))
                        role, fds, flags, _ = socket.recv_fds(receiver, 16, 1)
                        for fd in fds:
                            owned.callback(os.close, fd)
                        self.assertEqual(len(fds), 1)
                        self.assertFalse(flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC))
                        self.assertNotIn(role, pins)
                        pins[role] = fds[0]
                    self.assertEqual(set(pins), {b'wrapper', b'watchdog', b'actor', b'detached'})
                    _retire_fixture_probe(run, stop.close, None, primary)
                    ready = _fixture_poll(pins.values(), 0)
                    for role, pin in pins.items():
                        self.assertTrue(ready.get(pin, 0) & select.POLLIN, role)
                    self.assertEqual(run.returncode, _FIXTURE_ESCALATION_REAPED, primary.__notes__)
                    self.assertIn("fixture owner confirmed descendant retirement after escalation", primary.__notes__)
                finally:
                    stop.close()
                    if run.poll() is None:
                        run.terminate()
                        run.wait(timeout=5)

        # This second, independent subreaper owns the regression itself. It
        # retires any surviving processes even if the implementation fails.
        # Set the independent guardian's wait policy inside its forked process
        # even when exercising historical fixtures that inherited auto-reap.
        adopt = _fixture_adopt_orphans
        def adopt_for_regression():
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
            adopt()
        with patch.dict(globals(), _fixture_adopt_orphans=adopt_for_regression):
            self.assertEqual(_run_fixture_watchdog(drive, budget=20), ('pass', 0))

    def test_watchdog_wait_error_retires_owned_children_before_propagating(self):
        for cleanup_error in (None, OSError('retirement evidence unavailable')):
            with self.subTest(cleanup_error=cleanup_error):
                primary = ValueError('watchdog cancellation poll failed')
                with patch.object(os, 'fork', return_value=51001), \
                     patch.object(time, 'monotonic', return_value=100), \
                     patch(__name__+'._fixture_adopt_orphans'), \
                     patch(__name__+'._fixture_wait', side_effect=primary), \
                     patch(__name__+'._fixture_retire_adopted', side_effect=cleanup_error) as retire:
                    with self.assertRaises(ValueError) as caught:
                        _fixture_watch(lambda: self.fail('unexpected actor execution'), 1, 3, 4, set(), None)
                self.assertIs(caught.exception, primary)
                retire.assert_called_once_with(103)
                if cleanup_error is not None:
                    self.assertIn('retirement evidence unavailable', primary.__notes__[0])

    def test_watchdog_stall_budget_starts_after_detached_readiness(self):
        def inspect_watchdog(action, *, budget, ready_fd=None):
            self.assertIsNotNone(ready_fd, 'watchdog needs a post-setsid readiness descriptor')
            clock = [100]
            def poll(fds, timeout):
                self.assertIn(ready_fd, fds)
                self.assertEqual(timeout, 4)
                clock[0] += 2  # Scheduling exceeds the one-second stall budget.
                return {ready_fd: select.POLLIN}
            with patch.object(os, 'fork', return_value=51001), \
                 patch.object(time, 'monotonic', side_effect=lambda: clock[0]), \
                 patch(__name__+'._fixture_adopt_orphans'), patch.dict(globals(), _fixture_poll=poll), \
                 patch(__name__+'._fixture_wait', side_effect=[None, 0]) as wait, \
                 patch(__name__+'._fixture_kill_exact'), patch(__name__+'._fixture_retire_adopted', return_value=1), \
                 patch.object(os, 'write') as report, patch.object(os, '_exit', side_effect=SystemExit(0)):
                with self.assertRaises(SystemExit) as caught:
                    _fixture_watch(action, budget, ready_fd+1, ready_fd+2, set(), None, ready_fd=ready_fd)
            self.assertEqual(caught.exception.code, 0)
            self.assertEqual([c.args[1] for c in wait.call_args_list], [103, 105])
            report.assert_called_once_with(ready_fd+1, b'timeout:1')
            return 'timeout', 1

        with patch(__name__+'._run_fixture_watchdog', side_effect=inspect_watchdog), \
             patch.object(os, 'read', return_value=b'51002'), patch.object(os, 'pidfd_open', side_effect=ProcessLookupError):
            self.test_fixture_watchdog_recovers_stalled_actor_and_adopted_child()

    def test_detached_fixture_cleanup_uses_transferred_pidfd(self):
        import socket
        primary = RuntimeError('fixture communication failed')
        real_close = os.close
        pin = 88001
        with patch.object(subprocess, 'Popen') as launch, \
             patch.object(select, 'select', return_value=([1], [], [])), \
             patch.dict(globals(), _fixture_poll=lambda fds, _: {fds[0]: select.POLLIN}), \
             patch.object(socket, 'recv_fds', return_value=(b'P', [pin], 0, None)) as receive, \
             patch.object(os, 'set_inheritable'), patch.object(os, 'killpg'), \
             patch.object(os, 'pidfd_open', side_effect=AssertionError('numeric PID lookup during handoff')) as lookup, \
             patch.object(signal, 'pidfd_send_signal') as fallback, \
             patch.object(os, 'close', side_effect=lambda fd: None if fd == pin else real_close(fd)):
            run = launch.return_value
            run.stdout, run.stderr = io.BytesIO(b'51002\n'), io.BytesIO()
            run.wait.return_value = 1
            run.communicate.side_effect = primary
            with self.assertRaises(RuntimeError) as caught:
                self.check_terminal_sigint_probe("inherited")
            self.assertIs(caught.exception, primary)
            receive.assert_called_once()
            lookup.assert_not_called()
            fallback.assert_called_once_with(pin, signal.SIGKILL)

    def test_terminal_sigint_retires_adopted_detached_child(self):
        self.assertEqual(_run_fixture_watchdog(lambda: self.check_terminal_sigint_probe("inherited")), ('pass', 0))

    def test_forked_fixture_failures_exit_even_when_stderr_fails(self):
        class ChildExited(BaseException):
            pass

        for role in ('owner', 'wrapper', 'actor'):
            for outcome in ('pass', 'refusal', 'write failure', 'flush failure', 'escalation'):
                if outcome == 'escalation' and role != 'owner':
                    continue
                with self.subTest(role=role, outcome=outcome), ExitStack() as mocks:
                    primary = KeyboardInterrupt('fixture cancelled')
                    def action():
                        if outcome == 'escalation':
                            raise SystemExit(_FIXTURE_ESCALATION_REAPED)
                        if outcome != 'pass':
                            raise primary

                    stream = io.StringIO()
                    mocks.enter_context(patch.object(sys, 'stderr', stream))
                    if outcome in ('write failure', 'flush failure'):
                        mocks.enter_context(patch.object(stream, outcome.split()[0], side_effect=BrokenPipeError()))
                    mocks.enter_context(patch.object(signal, 'signal'))
                    mocks.enter_context(patch.object(signal, 'pthread_sigmask', return_value=set()))
                    mocks.enter_context(patch.object(signal, 'getsignal', return_value=signal.SIG_DFL))
                    mocks.enter_context(patch.object(os, 'listdir', return_value=['one-thread']))
                    mocks.enter_context(patch.object(os, 'pipe2', side_effect=[(3, 4), (5, 6)]))
                    mocks.enter_context(patch.object(os, 'fork', return_value=0))
                    mocks.enter_context(patch.object(os, 'close'))
                    mocks.enter_context(patch(__name__+'._fixture_adopt_orphans'))
                    leave = mocks.enter_context(patch.object(os, '_exit', side_effect=ChildExited()))
                    with self.assertRaises(ChildExited):
                        if role == 'actor':
                            _fixture_watch(action, 1, 4, 5, set(), None)
                        elif role == 'wrapper':
                            _fixture_own_terminal_probe(action)
                        else:
                            with patch(__name__+'._fixture_own_terminal_probe', side_effect=lambda *a, **kw: action()):
                                _run_fixture_watchdog(action)
                    expected = {'pass': 0, 'escalation': _FIXTURE_ESCALATION_REAPED}.get(outcome, 1)
                    leave.assert_called_once_with(expected)
                    if outcome == 'refusal':
                        self.assertIn('fixture cancelled', stream.getvalue())
                    if outcome in ('write failure', 'flush failure'):
                        self.assertIn('fixture stderr failed: BrokenPipeError', primary.__notes__)

    def test_terminal_sigint_requires_confirmed_normal_owner_exit(self):
        owner = 51001
        for case, exitcode in (('normal', 0), ('forced', _FIXTURE_ESCALATION_REAPED), ('failed', 1),
                               ('late', 0), ('unverified', None), ('child remains', 0),
                               ('already collected', 0), ('already collected late', 0)):
            with self.subTest(case=case), ExitStack() as stack:
                stack.enter_context(patch.dict(_FIXTURE_RETAINED_OWNER_WAITS, clear=True))
                primary = KeyboardInterrupt('terminal SIGINT')
                ordinary_wait = case.startswith('already collected')
                now, pending = 100., False

                def clock():
                    nonlocal pending
                    if pending:
                        pending = False
                        raise primary
                    return now

                def waitpid(target, flags):
                    nonlocal now, pending
                    self.assertEqual(flags, os.WNOHANG)
                    if target == -1:
                        if case == 'child remains':
                            return 0, 0
                        raise ChildProcessError()
                    self.assertEqual(target, owner)
                    if case in ('late', 'unverified'):
                        now = 105.  # Cancellation cleanup ends here.
                    elif case == 'already collected late':
                        now = 113.  # Original owner wait ends here.
                    pending = ordinary_wait
                    return (0, 0) if exitcode is None else (owner, exitcode << 8)

                stack.enter_context(patch.object(signal, 'signal'))
                stack.enter_context(patch.object(signal, 'getsignal', return_value=signal.SIG_DFL))
                stack.enter_context(patch.object(signal, 'pthread_sigmask', return_value=set()))
                stack.enter_context(patch.object(os, 'listdir', return_value=['one-thread']))
                stack.enter_context(patch.object(os, 'pipe2', side_effect=[(3, 4), (5, 6)]))
                stack.enter_context(patch.object(os, 'fork', return_value=owner))
                stack.enter_context(patch.object(os, 'write'))
                stack.enter_context(patch.object(os, 'read', return_value=b'pass:0'))
                stack.enter_context(patch.object(os, 'close'))
                wait = stack.enter_context(patch.object(os, 'waitpid', side_effect=waitpid))
                stack.enter_context(patch.object(time, 'monotonic', side_effect=clock))
                stack.enter_context(patch(__name__+'._fixture_poll', return_value={3: select.POLLIN},
                                          side_effect=None if ordinary_wait else primary))
                if case in ('normal', 'already collected'):
                    _fixture_terminal_sigint_probe(70, 71)
                else:
                    with self.assertRaises(KeyboardInterrupt) as caught:
                        _fixture_terminal_sigint_probe(70, 71)
                    self.assertIs(caught.exception, primary)
                    if case == 'forced':
                        self.assertIn('fixture owner confirmed descendant retirement after escalation', primary.__notes__)
                self.assertEqual([c.args[0] for c in wait.call_args_list].count(owner), 1)
                self.assertEqual(set(_FIXTURE_RETAINED_OWNER_WAITS),
                                 {(os.getpid(), owner)} if case == 'unverified' else set())

    def test_terminal_sigint_probe_handles_ignored_and_blocked_interrupt(self):
        original = signal.getsignal(signal.SIGINT), signal.pthread_sigmask(signal.SIG_BLOCK, set())
        for mode in ("default", "ignore", "block", "ignore-block"):
            with self.subTest(mode=mode):
                self.assertEqual(_run_fixture_watchdog(lambda: self.check_terminal_sigint_probe(mode)), ('pass', 0))
        self.assertEqual(original, (signal.getsignal(signal.SIGINT), signal.pthread_sigmask(signal.SIG_BLOCK, set())))

    def check_terminal_sigint_probe(self, mode):
        code = """
import runpy, signal, sys
fixtures = runpy.run_path(sys.argv[1])
mode = sys.argv[4]
if mode != 'inherited':
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
    signal.signal(signal.SIGINT, signal.SIG_IGN if 'ignore' in mode else signal.default_int_handler)
    signal.pthread_sigmask(signal.SIG_BLOCK if 'block' in mode else signal.SIG_UNBLOCK, {signal.SIGINT})
def probe():
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())
    fixtures['_fixture_terminal_sigint_probe'](int(sys.argv[2]), int(sys.argv[3]))
    if signal.pthread_sigmask(signal.SIG_BLOCK, set()) != mask - {signal.SIGINT}:
        raise RuntimeError("terminal probe changed an unrelated signal mask")
fixtures['_fixture_own_terminal_probe'](probe)
"""
        self.assertTrue(hasattr(os,"pidfd_open"))
        with ExitStack() as owned:
            stop_r,stop_w=os.pipe2(os.O_CLOEXEC)
            def request_stop():
                nonlocal stop_w
                if stop_w is not None:
                    fd,stop_w=stop_w,None
                    os.close(fd)
            _fixture_own_close(owned,lambda:os.close(stop_r),"fixture control reader")
            _fixture_own_close(owned,request_stop,"fixture control writer")
            identity,sender=socket.socketpair(socket.AF_UNIX,socket.SOCK_SEQPACKET)
            _fixture_own_close(owned,identity.close,"fixture identity reader")
            _fixture_own_close(owned,sender.close,"fixture identity writer")
            run=child_pin=None
            try:
                run=subprocess.Popen([sys.executable,*("-O",)*sys.flags.optimize,"-B","-c",code,__file__,
                                      str(stop_r),str(sender.fileno()),mode],
                                     pass_fds=(stop_r,sender.fileno()),start_new_session=True,
                                     stdout=subprocess.PIPE,stderr=subprocess.PIPE)
                _fixture_own_close(owned,run.stdout.close,"fixture stdout")
                _fixture_own_close(owned,run.stderr.close,"fixture stderr")
                sender.close()
                self.assertTrue(_fixture_poll([identity.fileno()],4),"detached fixture not ready")
                marker,pins,flags,_=socket.recv_fds(identity,1,1)
                for pin in pins:
                    _fixture_own_close(owned,lambda fd=pin:os.close(fd),"detached fixture pidfd close")
                self.assertEqual((marker,len(pins),flags & (socket.MSG_CTRUNC|socket.MSG_TRUNC)),(b'P',1,0))
                child_pin=pins[0]
                os.set_inheritable(child_pin,False)
                os.killpg(run.pid,signal.SIGINT)
                _,err=run.communicate(timeout=7)
                self.assertEqual(run.returncode,0,err.decode(errors="replace"))
                self.assertTrue(_fixture_poll([child_pin],0).get(child_pin,0)&select.POLLIN,
                                "detached fixture left running")
            except BaseException as error:
                if run is not None:
                    _retire_fixture_probe(run,request_stop,child_pin,error)
                raise

    def test_readiness_failure_requests_watchdog_cleanup_before_escalation(self):
        for stalled in (False,True):
            with self.subTest(stalled=stalled), patch.object(subprocess,"Popen") as launch, \
                 patch.object(select,"select",return_value=([],[],[])), patch.object(os,"killpg") as group_signal, \
                 patch.object(os,"pidfd_open") as pin:
                run=launch.return_value
                run.__enter__.return_value=run
                run.stdout,run.stderr=io.BytesIO(),io.BytesIO()
                run.poll.return_value=None
                events=[]
                def wait(*,timeout):
                    control=launch.call_args.kwargs["pass_fds"][0]
                    observer=select.poll()
                    observer.register(control,select.POLLHUP)
                    events.append(("wait",timeout,bool(observer.poll(0))))
                    if stalled and len(events)==1:
                        raise subprocess.TimeoutExpired("probe",timeout)
                    return 0
                run.wait.side_effect=wait
                run.terminate.side_effect=lambda:events.append(("request owner escalation",))
                with patch.dict(globals(),_fixture_poll=lambda *args:{}), \
                     self.assertRaisesRegex(AssertionError,"detached fixture not ready") as caught:
                    self.check_terminal_sigint_probe("inherited")
                self.assertEqual(events,[("wait",6,True)] + ([("request owner escalation",),("wait",5,True)] if stalled else []))
                self.assertEqual(getattr(caught.exception,"__notes__",[]),
                                 ["fixture watchdog retirement not verified: TimeoutExpired"] if stalled else [])
                group_signal.assert_not_called()
                pin.assert_not_called()

    def test_fixture_probe_pidfd_close_preserves_first_failure(self):
        real_close=os.close
        for primary in (None,RuntimeError("handoff failed")):
            with self.subTest(primary=primary), patch.object(subprocess,"Popen") as launch:
                run=launch.return_value
                run.__enter__.return_value=run
                run.stdout,run.stderr=io.BytesIO(b"123\n"),io.BytesIO()
                run.returncode=run.wait.return_value=0
                run.communicate.return_value=(b"",b"")
                run.communicate.side_effect=primary
                close_error=OSError("pidfd close failed")
                attempted=[]
                def close(fd):
                    if fd==88001:
                        attempted.append(fd)
                        raise close_error
                    real_close(fd)
                with patch.dict(globals(),_fixture_poll=lambda fds,_:{fds[0]:select.POLLIN}), \
                     patch.object(socket,"recv_fds",return_value=(b'P',[88001],0,None)), \
                     patch.object(os,"set_inheritable"), patch.object(os,"killpg"), \
                     patch.object(signal,"pidfd_send_signal"), patch.object(os,"close",side_effect=close):
                    expected=close_error if primary is None else primary
                    with self.assertRaises(type(expected)) as caught:
                        self.check_terminal_sigint_probe("inherited")
                    self.assertIs(caught.exception,expected)
                    self.assertEqual(attempted,[88001])
                    if primary is not None:
                        self.assertIn("detached fixture pidfd close: OSError",primary.__notes__)

    def test_watchdog_rejects_ignored_sigchld_before_resources_or_fork(self):
        owner=51001
        for disposition in (signal.SIG_IGN,signal.SIG_DFL):
            with self.subTest(disposition=disposition), ExitStack() as stack:
                stack.enter_context(patch.object(signal,'getsignal',return_value=disposition))
                stack.enter_context(patch.object(signal,'pthread_sigmask',return_value=set()))
                stack.enter_context(patch.object(os,'listdir',return_value=['one-thread']))
                pipes=stack.enter_context(patch.object(os,'pipe2',side_effect=[(3,4),(5,6)]))
                fork=stack.enter_context(patch.object(os,'fork',return_value=owner))
                stack.enter_context(patch.object(os,'close'))
                stack.enter_context(patch.object(os,'read',return_value=b'pass:0'))
                stack.enter_context(patch.dict(globals(),_fixture_poll=lambda *_:{3:select.POLLIN}))
                wait=stack.enter_context(patch.object(os,'waitpid',return_value=(owner,0)))
                if disposition==signal.SIG_IGN:
                    with self.assertRaisesRegex(AssertionError,'caller ignores SIGCHLD'):
                        _run_fixture_watchdog(lambda:None)
                    pipes.assert_not_called()
                    fork.assert_not_called()
                    wait.assert_not_called()
                else:
                    self.assertEqual(_run_fixture_watchdog(lambda:None),('pass',0))
                    fork.assert_called_once_with()
                    wait.assert_called_once_with(owner,os.WNOHANG)

    def test_watchdog_owner_wait_preserves_first_interrupt_and_consumed_status(self):
        owner=51001
        for case in ('uninterrupted cleanup','before consumption','after consumption','pending terminal interrupt',
                     'cutoff before consumption','cutoff after consumption','ordinary wait already consumed'):
            with self.subTest(case=case), ExitStack() as stack:
                stack.enter_context(patch.dict(_FIXTURE_RETAINED_OWNER_WAITS, clear=True))
                primary=KeyboardInterrupt('first cancellation')
                secondary=KeyboardInterrupt('cleanup interrupted')
                now=100.0
                normal=case=='ordinary wait already consumed'
                pending=None
                blocked=False
                queued=False
                checks=[]
                consumed=[]
                interruptions=[]
                def clock():
                    nonlocal pending,now
                    if pending is not None:
                        error,pending=pending,None
                        interruptions.append(error)
                        if case=='cutoff after consumption': now=105.0
                        raise error
                    return now
                def mask(how,signals):
                    nonlocal blocked,queued
                    previous={signal.SIGINT} if blocked else set()
                    if how==signal.SIG_BLOCK:
                        blocked=blocked or signal.SIGINT in signals
                    elif how==signal.SIG_SETMASK:
                        blocked=signal.SIGINT in signals
                    if queued and not blocked:
                        queued=False
                        interruptions.append(secondary)
                        raise secondary
                    return previous
                def waitpid(pid,flags):
                    nonlocal now,pending,queued
                    self.assertEqual((pid,flags),(owner,os.WNOHANG))
                    checks.append(now)
                    if len(checks)==1 and case in ('before consumption','cutoff before consumption'):
                        now=105.0 if case.startswith('cutoff') else 104.0
                        interruptions.append(secondary)
                        raise secondary
                    self.assertFalse(consumed,'owner exit consumed twice')
                    consumed.append(pid)
                    if case=='pending terminal interrupt':
                        self.assertTrue(blocked,'SIGINT during consuming wait must be deferred until status is recorded')
                        queued=True
                    if normal or case in ('after consumption','cutoff after consumption'):
                        pending=primary if normal else secondary
                    return pid,0 if normal else _FIXTURE_ESCALATION_REAPED << 8
                stack.enter_context(patch.object(signal,'getsignal',return_value=signal.SIG_DFL))
                stack.enter_context(patch.object(signal,'pthread_sigmask',side_effect=mask))
                stack.enter_context(patch.object(os,'listdir',return_value=['one-thread']))
                stack.enter_context(patch.object(os,'pipe2',side_effect=[(3,4),(5,6)]))
                stack.enter_context(patch.object(os,'fork',return_value=owner))
                stack.enter_context(patch.object(os,'close'))
                stack.enter_context(patch.object(os,'write'))
                stack.enter_context(patch.object(os,'read',return_value=b'pass:0'))
                stack.enter_context(patch.object(os,'waitpid',side_effect=waitpid))
                stack.enter_context(patch.object(time,'monotonic',side_effect=clock))
                stack.enter_context(patch(__name__+'._fixture_poll',return_value={3:select.POLLIN},
                                          side_effect=None if normal else primary))
                with self.assertRaises(KeyboardInterrupt) as caught:
                    _run_fixture_watchdog(lambda:None)
                self.assertIs(caught.exception,primary)
                self.assertFalse(blocked)
                if case!='uninterrupted cleanup':
                    self.assertEqual(interruptions,[primary if normal else secondary])
                self.assertEqual(checks,[100.0,104.0] if case=='before consumption' else [100.0])
                self.assertEqual(consumed,[] if case=='cutoff before consumption' else [owner])
                self.assertEqual(set(_FIXTURE_RETAINED_OWNER_WAITS),
                                 {(os.getpid(), owner)} if case=='cutoff before consumption' else set())
                if normal: note='fixture watchdog owner exit 0 already collected'
                elif case=='cutoff before consumption': note='fixture watchdog retirement not verified'
                elif case=='cutoff after consumption':
                    note=f'fixture watchdog owner exit {_FIXTURE_ESCALATION_REAPED} collected without timely retirement confirmation'
                else: note='fixture owner confirmed descendant retirement after escalation'
                self.assertIn(note,primary.__notes__)

    def test_watchdog_owner_cleanup_clock_interruption_is_bounded(self):
        owner=51001
        for case,expected_misses in (('no initial time',2),('no wait time',2),('no time after exit',3),
                                     ('clock recovers',1)):
            with self.subTest(case=case), ExitStack() as stack:
                stack.enter_context(patch.dict(_FIXTURE_RETAINED_OWNER_WAITS, clear=True))
                first=KeyboardInterrupt('primary')
                pending=False
                misses=[]
                def clock():
                    nonlocal pending
                    if pending:
                        misses.append(1)
                        self.assertLessEqual(len(misses),expected_misses,'unbounded clock retry')
                        pending=case!='clock recovers'
                        raise KeyboardInterrupt('cleanup clock interrupted')
                    return 100.0
                def cancel(*args):
                    nonlocal pending
                    pending=case=='no initial time'
                    raise first
                def notify(fd,payload):
                    nonlocal pending
                    self.assertEqual((fd,struct.unpack('!d',payload)),(6,(100.0,)))
                    pending=case in ('no wait time','clock recovers')
                    return len(payload)
                def waitpid(pid,flags):
                    nonlocal pending
                    self.assertEqual((pid,flags),(owner,os.WNOHANG))
                    pending=case=='no time after exit'
                    return pid,_FIXTURE_ESCALATION_REAPED << 8
                stack.enter_context(patch.object(signal,'getsignal',return_value=signal.SIG_DFL))
                stack.enter_context(patch.object(signal,'pthread_sigmask',return_value=set()))
                stack.enter_context(patch.object(os,'listdir',return_value=['one-thread']))
                stack.enter_context(patch.object(os,'pipe2',side_effect=[(3,4),(5,6)]))
                stack.enter_context(patch.object(os,'fork',return_value=owner))
                closed=stack.enter_context(patch.object(os,'close'))
                sent=stack.enter_context(patch.object(os,'write',side_effect=notify))
                wait=stack.enter_context(patch.object(os,'waitpid',side_effect=waitpid))
                stack.enter_context(patch.object(time,'monotonic',side_effect=clock))
                stack.enter_context(patch(__name__+'._fixture_poll',side_effect=cancel))
                with self.assertRaises(KeyboardInterrupt) as caught:
                    _run_fixture_watchdog(lambda:None)
                self.assertIs(caught.exception,first)
                self.assertEqual(len(misses),expected_misses)
                self.assertEqual(sent.call_count,int(case!='no initial time'))
                self.assertEqual([call.args for call in closed.call_args_list].count((6,)),1)
                self.assertEqual(wait.call_count,int(case in ('no time after exit','clock recovers')))
                self.assertEqual(set(_FIXTURE_RETAINED_OWNER_WAITS),
                                 {(os.getpid(), owner)} if case in ('no initial time','no wait time') else set())
                if case=='no time after exit':
                    note=f'fixture watchdog owner exit {_FIXTURE_ESCALATION_REAPED} collected without timely retirement confirmation'
                elif case=='clock recovers':
                    note='fixture owner confirmed descendant retirement after escalation'
                else:
                    note='fixture watchdog retirement not verified'
                self.assertIn(note,first.__notes__)

    def test_fixture_watchdog_reaps_on_wrapper_cancellation(self):
        r,w=os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
        parent=os.getpid()
        real_poll=_fixture_poll
        real_wait=_fixture_wait
        real_fork=os.fork
        cancelled=KeyboardInterrupt()
        observed=[]
        owners=[]
        owner_status=[]
        def fork():
            pid=real_fork()
            if pid and os.getpid()==parent:
                owners.append(pid)
            return pid
        def wait(pid,end,**kwargs):
            status=real_wait(pid,end,**kwargs)
            if os.getpid()==parent:
                owner_status.append((pid,status))
            return status
        def actor():
            os.write(w,str(os.getpid()).encode())
            time.sleep(15)
        def interrupt(fds,timeout):
            if os.getpid()==parent:
                if not real_poll([r],2):
                    self.fail('watchdog actor did not start')
                observed.append(int(os.read(r,32)))
                raise cancelled
            return real_poll(fds,timeout)
        try:
            with patch.object(os,'fork',new=fork), patch.dict(globals(),_fixture_poll=interrupt,_fixture_wait=wait):
                with self.assertRaises(KeyboardInterrupt) as caught:
                    _run_fixture_watchdog(actor,budget=12)
            self.assertIs(caught.exception,cancelled)
            self.assertEqual(len(observed),1)
            with self.assertRaises(ProcessLookupError):
                os.pidfd_open(observed[0])
            self.assertEqual(len(owners),1)
            self.assertEqual(owner_status,[(owners[0],0)],'caller must reap its own watchdog owner')
        finally:
            os.close(r); os.close(w)

    def test_wrapper_cancellation_preserves_another_childs_wait_status(self):
        def exercise():
            other=os.fork()
            if other==0:
                os._exit(37)
            try:
                # Keep an exited sibling waitable throughout the cancellation test.
                seen=os.waitid(os.P_PID,other,os.WEXITED|os.WNOWAIT)
                self.assertEqual((seen.si_pid,seen.si_status),(other,37))
                self.test_fixture_watchdog_reaps_on_wrapper_cancellation()
            finally:
                try:
                    pid,status=os.waitpid(other,os.WNOHANG)
                except ChildProcessError:
                    pid,status=None,None
            self.assertEqual(pid,other,'cancellation test consumed the sibling exit')
            self.assertEqual(os.waitstatus_to_exitcode(status),37)
        self.assertEqual(_run_fixture_watchdog(exercise,budget=16),('pass',0))

    def test_watchdog_owner_shares_caller_cleanup_deadline_after_delayed_notification(self):
        now=100.0
        owner,watchdog=51001,51002
        cancelled=KeyboardInterrupt('caller cancelled')
        pipes=[(3,4),(5,6)]
        def wait_owner(pid,end,*,owner_exit):
            nonlocal now
            self.assertEqual((pid,end),(owner,105.0))
            send.assert_called_once()
            writer,stamp=send.call_args.args
            self.assertEqual(writer,6)
            self.assertIn((6,),[call.args for call in close.call_args_list])
            self.assertEqual(struct.unpack('!d',stamp),(100.0,))
            # Deliver the notification late, while some cooperative time remains.
            now=102.9
            def wait_watchdog(pid,deadline,*,cancelled):
                nonlocal now
                self.assertEqual(pid,watchdog)
                self.assertFalse(cancelled())
                now=103.0
                self.assertTrue(cancelled())
                return None
            with patch.dict(globals(),_fixture_poll=lambda *_:{5:select.POLLHUP},
                            _fixture_wait=wait_watchdog,_fixture_adopt_orphans=lambda:None), \
                 patch.object(os,'read',return_value=stamp), patch.object(signal,'signal'), \
                 patch(__name__+'._fixture_retire_adopted',return_value=1) as retire, \
                 self.assertRaises(SystemExit) as stopped:
                _fixture_own_terminal_probe(lambda:self.fail('unexpected watchdog entry'),cancel_fd=5)
            retire.assert_called_once_with(104.75)
            self.assertEqual(stopped.exception.code,_FIXTURE_ESCALATION_REAPED)
            owner_exit.append(stopped.exception.code << 8)
            return stopped.exception.code << 8
        with patch.object(os,'listdir',return_value=['task']), patch.object(os,'fork',side_effect=[owner,watchdog]), \
             patch.object(os,'pipe2',side_effect=pipes), patch.object(os,'write') as send, \
             patch.object(os,'close') as close, patch.object(signal,'pthread_sigmask'), \
             patch.object(time,'monotonic',side_effect=lambda:now), \
             patch(__name__+'._fixture_poll',side_effect=cancelled), patch.dict(globals(),_fixture_wait=wait_owner), \
             self.assertRaises(KeyboardInterrupt) as caught:
            _run_fixture_watchdog(lambda:self.fail('unexpected owner entry'))
        self.assertIs(caught.exception,cancelled)
        self.assertIn('fixture owner confirmed descendant retirement after escalation',cancelled.__notes__)

    def test_owner_reports_retirement_unverified_when_first_census_has_no_budget(self):
        stamp = struct.pack('!d', 100.0)
        for delay in (4.75, 5.0):
            with self.subTest(delay=delay):
                def wait_for_notification(pid, end, *, cancelled):
                    self.assertEqual(pid, 51001)
                    self.assertTrue(cancelled())
                    return None

                with patch.dict(globals(), _fixture_wait=wait_for_notification,
                                _fixture_adopt_orphans=lambda: None,
                                _fixture_poll=lambda *_: {5: select.POLLIN}), \
                     patch.object(os, 'fork', return_value=51001), patch.object(os, 'read', return_value=stamp), \
                     patch.object(signal, 'pthread_sigmask'), patch.object(signal, 'signal'), \
                     patch.object(time, 'monotonic', return_value=100.0 + delay), \
                     patch('builtins.open', side_effect=[io.BytesIO(b'51001'), io.BytesIO(b'')]) as census, \
                     patch(__name__+'._fixture_kill_exact', side_effect=lambda pid,end,stopped: stopped.add(pid)) as stop, \
                     patch.object(os, 'waitid', side_effect=ChildProcessError) as prove, \
                     patch.object(os, 'waitpid', return_value=(51001,signal.SIGKILL)) as reap, \
                     self.assertRaisesRegex(AssertionError, 'retirement unverified: deadline reached before first descendant census'):
                    _fixture_own_terminal_probe(self.fail, cancel_fd=5)
                self.assertEqual(census.call_count, 2)
                self.assertEqual(stop.call_count, 1)
                self.assertEqual(stop.call_args.args[:2], (51001, 100.0 + delay + 3))
                reap.assert_called_once_with(51001, os.WNOHANG)
                prove.assert_called_once_with(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)

    def test_direct_watchdog_owner_retires_stalled_tree_after_cancellation_eof(self):
        def drive(late):
            caller=os.getpid()
            real_poll=_fixture_poll
            real_write=os.write
            cancelled=KeyboardInterrupt('fixture caller cancelled')
            with ExitStack() as owned:
                receiver,sender=socket.socketpair(socket.AF_UNIX,socket.SOCK_SEQPACKET)
                owned.enter_context(receiver)
                owned.enter_context(sender)
                pins={}

                def announce(role):
                    fd=os.pidfd_open(os.getpid())
                    try:
                        if socket.send_fds(sender,[role],[fd])!=1:
                            raise AssertionError('missing fixture identity')
                    finally:
                        os.close(fd)

                def stalled_watchdog(action,budget,w,cancel_r,mask,stop_fd,ready_fd=None,*,require_startup_exit=False):
                    # Match the real ancestry but never service the cancellation pipe.
                    _fixture_adopt_orphans()
                    if os.fork()==0:
                        if os.fork()==0:
                            os.setsid()
                            announce(b'D')
                        else:
                            announce(b'A')
                    else:
                        announce(b'W')
                    time.sleep(15)
                    os._exit(1)

                def interrupt(fds,timeout):
                    if os.getpid()!=caller:
                        return real_poll(fds,timeout)
                    end=time.monotonic()+4
                    while len(pins)<3:
                        self.assertTrue(real_poll([receiver.fileno()], end-time.monotonic()),'missing fixture pidfd')
                        role,received,flags,_=socket.recv_fds(receiver,1,1)
                        for fd in received: owned.callback(os.close,fd)
                        self.assertEqual(len(received),1)
                        self.assertFalse(flags & (socket.MSG_CTRUNC|socket.MSG_TRUNC))
                        self.assertNotIn(role,pins)
                        pins[role]=received[0]
                    raise cancelled

                def send_cancellation(fd, payload):
                    if late and os.getpid() == caller and len(payload) == 8:
                        # Deliver an already-aged timestamp to the independent
                        # owner without delaying the test or the caller's wait.
                        payload=struct.pack('!d',struct.unpack('!d',payload)[0] - 5)
                    return real_write(fd,payload)

                with patch.dict(globals(),_fixture_watch=stalled_watchdog,_fixture_poll=interrupt), \
                     patch.object(os, 'write', side_effect=send_cancellation), \
                     self.assertRaises(KeyboardInterrupt) as caught:
                    _run_fixture_watchdog(lambda:None, budget=12)
                self.assertIs(caught.exception,cancelled)
                self.assertEqual(set(pins),{b'W',b'A',b'D'})
                events=real_poll(pins.values(),0)
                for role,fd in pins.items():
                    self.assertTrue(events.get(fd,0)&select.POLLIN,role)
                with self.assertRaises(ChildProcessError):
                    os.waitpid(-1,os.WNOHANG)
                timely_note='fixture owner confirmed descendant retirement after escalation'
                if late:
                    self.assertNotIn(timely_note,cancelled.__notes__)
                    self.assertIn('fixture owner cleanup exited with status 1',cancelled.__notes__)
                else:
                    self.assertIn(timely_note,cancelled.__notes__)

        # Enclose the adversarial fixture itself, including on historical implementations.
        for late in (False,True):
            with self.subTest(late_notification=late):
                self.assertEqual(_run_fixture_watchdog(lambda:drive(late),budget=16),('pass',0))

    def test_fixture_watchdog_recovers_stalled_actor_and_adopted_child(self):
        r, w = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
        try:
            def stall():
                if os.fork() == 0:
                    os.setsid()
                    os.write(w, str(os.getpid()).encode())
                    time.sleep(15)
                    os._exit(0)
                time.sleep(15)

            self.assertEqual(_run_fixture_watchdog(stall, budget=1, ready_fd=r), ("timeout", 1))
            child = int(os.read(r, 32))
            with self.assertRaises(ProcessLookupError):
                os.pidfd_open(child)
        finally:
            os.close(r)
            os.close(w)

    def test_fixture_watchdog_does_not_credit_recovered_leak(self):
        reader, writer = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
        try:
            def leak():
                if os.fork() == 0:
                    os.write(writer, b'R')
                    time.sleep(15)
                    os._exit(0)

            self.assertEqual(_run_fixture_watchdog(leak,budget=4,ready_fd=reader,require_startup_exit=True),('failed',1))
        finally:
            os.close(reader)
            os.close(writer)


class PairedReadAlignmentContractTests(unittest.TestCase):
    def setUp(self):
        self.api = module()
        self.temporary = tempfile.TemporaryDirectory(prefix="alignment-unit-")
        self.addCleanup(self.temporary.cleanup)
        self.addCleanup(_fixture_drain_retained_owners)
        self.work = Path(self.temporary.name)
        self.counter = 0

    @contextmanager
    def mocked_native_custody(self):
        """Isolate only a constructed launcher; never clear a native birth."""
        launcher = self.api._launch_native
        self.assertIsInstance(launcher, unittest.mock.Mock)
        self.assertIsNone(launcher._mock_wraps)
        original_slot, original_lock = self.api._NATIVE_CUSTODY_SLOT, self.api._NATIVE_CUSTODY_LOCK
        original_owner = self.api._NativeOutputOwner
        self.assertTrue(original_lock.acquire(blocking=False), "Original custody is being updated")
        try:
            previous = original_slot[0]
            if previous is not None:
                self.assertIs(type(previous), self.api._NativeCustody, "Unknown original custody remains visible")
                # The same production predicate admits completed native metadata.
                # Incomplete native work is never hidden behind constructed state.
                self.assertTrue(previous.releasable(), "Incomplete original custody remains visible")
            slot, output_owners, forbidden = [None], [], []
            born = [False]

            def deny_native_operation(name):
                def denied(*args, **kwargs):
                    forbidden.append(name)
                    raise AssertionError("A constructed custody case cannot call " + name)
                return denied

            def launch(*args, **kwargs):
                birth = kwargs["birth_owner"]
                self.assertIsNone(birth[0])
                try:
                    result = launcher(*args, **kwargs)
                    self.assertIs(type(result), SimpleNamespace,
                                  "Only the explicit synthetic child shape is admitted")
                    return result
                finally:
                    born[0] = born[0] or birth[0] is not None
                    self.assertIsNone(birth[0], "Never discard a published native birth")

            def observe_output(*args, **kwargs):
                output = original_owner(*args, **kwargs)
                output_owners.append(output)
                return output

            # Every call site primes queue before its clock patches. This context
            # enters inside those patches, so its cleanup runs before restoration.
            with ExitStack() as guards:
                guards.enter_context(patch.object(self.api, "_load_native_spawn", side_effect=deny_native_operation("_load_native_spawn")))
                guards.enter_context(patch.object(self.api, "_launch_native", new=launch))
                guards.enter_context(patch.object(self.api, "_NativeOutputOwner", side_effect=observe_output))
                guards.enter_context(patch.object(os, "fork", side_effect=deny_native_operation("os.fork")))
                guards.enter_context(patch.object(subprocess, "Popen", side_effect=deny_native_operation("subprocess.Popen")))
                for name in ("posix_spawn", "posix_spawnp"):
                    if hasattr(os, name):
                        guards.enter_context(patch.object(os, name, side_effect=deny_native_operation("os." + name)))
                for label, target, names in (
                        ("os", os, ("waitpid", "waitid", "wait4", "pidfd_open", "getpgid", "kill", "killpg")),
                        ("signal", signal, ("pidfd_send_signal",)),
                        ("api", self.api, ("_signal_group", "_group_usage", "_wait_terminal_pidfd"))):
                    for name in names:
                        operation = getattr(target, name)
                        if not isinstance(operation, unittest.mock.Mock) or operation._mock_wraps is not None:
                            guards.enter_context(patch.object(target, name, side_effect=deny_native_operation(label + "." + name)))
                trace_factory = self.api._RuntimeTrace
                trace_target = (trace_factory._mock_return_value if isinstance(trace_factory, unittest.mock.Mock)
                                else trace_factory)
                if trace_target is not unittest.mock.DEFAULT and hasattr(trace_target, "_ptrace"):
                    operation = trace_target._ptrace
                    if not isinstance(operation, unittest.mock.Mock) or operation._mock_wraps is not None:
                        guards.enter_context(patch.object(trace_target, "_ptrace", side_effect=deny_native_operation("trace._ptrace")))
                self.api._NATIVE_CUSTODY_SLOT = slot
                self.api._NATIVE_CUSTODY_LOCK = threading.Lock()
                try:
                    yield SimpleNamespace(slot=slot, outputs=output_owners, launcher=launcher)
                finally:
                    # These are bounded, nonblocking constructed output files.
                    # Failure to observe completion leaves this slot in place.
                    for output in output_owners:
                        output.stop()
                        self.assertTrue(output.done.wait(1),
                                        "Constructed output must finish before mock restoration")
                        if output.thread.ident is not None:
                            output.thread.join(timeout=1)
                        self.assertFalse(output.thread.is_alive())
                        self.assertTrue(all(stream.closed for stream in output.streams.values()))
                    current = slot[0]
                    self.assertFalse(born[0])
                    if current is not None:
                        self.assertIs(type(current), self.api._NativeCustody)
                        self.assertIsNone(current.birth_owner[0])
                        self.assertTrue(current.proc is None or type(current.proc) is SimpleNamespace)
                    self.assertEqual(forbidden, [], "A refused native operation must not be hidden by product cleanup")
                    self.assertIs(self.api._NATIVE_CUSTODY_SLOT, slot)
                    self.api._NATIVE_CUSTODY_SLOT = original_slot
                    self.api._NATIVE_CUSTODY_LOCK = original_lock
        finally:
            original_lock.release()

    def run_mocked_native(self, *args, **kwargs):
        with self.mocked_native_custody():
            return self.api._run_native(*args, **kwargs)

    def snapshot(self, r1=None, r2=None, *, profile=None):
        if r1 is None:
            r1, r2 = fixture_pair()
        self.counter += 1
        workspace = self.work / ("snapshot-" + str(self.counter))
        workspace.mkdir()
        selected_profile = bound_profile(r1, r2) if profile is None else profile
        value = self.api._snapshot_inputs(r1, r2, selected_profile, workspace, time.monotonic() + 30)
        self.addCleanup(value.close)
        return value

    def vectors(self, records, **kwargs):
        self.counter += 1
        return write_vectors(self.work / ("vectors-" + str(self.counter)), records, **kwargs)

    def validate(self, snapshot, paths):
        return self.api._validate_alignment_outputs(
            snapshot, contigs=CONTIGS, read_group=RG, **paths, deadline=time.monotonic() + 30,
        )

    def failure(self, code, callback):
        with self.assertRaises(self.api._Failure) as caught:
            callback()
        self.assertEqual(caught.exception.code, code)

    def capture_command_receipts(self):
        """Observe real persistence without adding clock reads or storage work."""
        previous = getattr(self, "_command_receipt_observation", None)
        if previous is not None:
            previous.stop()
        observations = {}
        original_store = self.api._store_command_receipt

        def store(path, receipt, deadline):
            observation = SimpleNamespace(receipt=None, deadline=deadline, clocks=[], error=None)
            self.assertNotIn(path, observations)
            observations[path] = observation
            original_clock = self.api.time.monotonic

            def clock():
                try:
                    value = original_clock()
                except BaseException as error:
                    observation.clocks.append(error)
                    raise
                observation.clocks.append(value)
                return value

            try:
                with patch.object(self.api.time, "monotonic", side_effect=clock):
                    return original_store(path, receipt, deadline)
            except BaseException as error:
                observation.error = error
                raise
            finally:
                observation.receipt = copy.deepcopy(receipt)

        observer = patch.object(self.api, "_store_command_receipt", side_effect=store)
        observer.start()
        self._command_receipt_observation = observer
        self.addCleanup(observer.stop)
        return observations

    def command_receipt_evidence(self, path, observations):
        """Require durable admitted bytes; identify exhausted evidence as memory only."""
        observation = observations[path]
        self.assertTrue(observation.clocks, "Receipt persistence did not check its effective deadline")
        admitted = [not isinstance(stamp, BaseException) and stamp < observation.deadline
                    for stamp in observation.clocks]
        if all(admitted):
            self.assertIsNone(observation.error, "Admitted diagnostic persistence failed")
            saved = json.loads(path.read_bytes())
            self.assertEqual(saved, observation.receipt)
            return saved
        self.assertEqual(observation.receipt["status"], "FAIL")
        if not admitted[0]:
            self.assertFalse(path.exists(), "Unadmitted refusal created a diagnostic file")
        elif path.exists():
            # A write admitted before a clock failure may leave empty or
            # complete FAIL bytes. Neither is evidence of a successful command.
            self.assertIn(path.read_bytes(), (b"", canonical(observation.receipt) + b"\n"))
        return observation.receipt

    def unused_resources(self):
        return self.api.AlignmentResources(
            self.work / "reference.fna", self.work / "reference.fna.fai",
            self.work / "reference.dict", self.work / "reference-index",
            self.work / "bwa-mem2.sse41", self.work / "samtools", self.work,
        )

    def test_refusal_schema_reads_keep_original_deadline(self):
        original_read = self.api._read_bounded
        result_schema = self.api.ROOT / self.api.SCHEMA_PATH
        artifact_schema = self.api.ROOT / "schemas/artifact-manifest.v1.schema.json"
        cutoff = 105.0
        for boundary in ("expired_entry", "between_schemas", "admitted"):
            with self.subTest(schema_admission=boundary):
                clock = [cutoff if boundary == "expired_entry" else 100.0]
                reads = []
                primary = self.api._Failure("input_identity_changed")

                def observed_read(path, *args, **kwargs):
                    reads.append((path, clock[0]))
                    raw = original_read(path, *args, **kwargs)
                    if boundary == "between_schemas" and path == result_schema:
                        clock[0] = cutoff
                    return raw

                with patch.object(self.api.time, "monotonic", side_effect=lambda: clock[0]), \
                        patch.object(self.api, "_read_bounded", side_effect=observed_read):
                    result = self.api._refusal(
                        primary.code, initiating_error=primary, deadline=cutoff)

                expected_reads = ([] if boundary == "expired_entry" else [result_schema]
                                  if boundary == "between_schemas" else [result_schema, artifact_schema])
                self.assertEqual([path for path, _ in reads], expected_reads)
                self.assertTrue(all(admitted_at < cutoff for _, admitted_at in reads))
                self.assertFalse(result.is_valid)
                self.assertEqual(result.artifacts, ())
                self.assertEqual(result.to_dict(), self.api._payload(code=primary.code))
                if boundary == "admitted":
                    self.assertEqual(getattr(primary, "__notes__", []), [])
                else:
                    self.assertEqual(primary.__notes__, ["_refusal.validation: deadline_exceeded"])

    def test_quality_cleanup_receipt_keeps_original_deadline(self):
        original_unlink = Path.unlink
        original_json = self.api._private_json
        original_open = open
        original_sync = self.api.os.fsync
        cutoff = 105.0
        for boundary in ("expired", "admitted", "expires_after_write"):
            with self.subTest(quality_cleanup_admission=boundary):
                work = self.work / ("quality-cleanup-" + boundary)
                work.mkdir()
                temporary = work / "alignment-quality.tmp.bam"
                receipt_path = work / "alignment-quality.cleanup.json"
                clock, closed, unlinks, admissions, flushes = [100.0], [], [], [], []
                primary = self.api._Failure("truncated_output")
                snapshot = object()

                def source_records():
                    yield b"constructed source header"

                def fail_header(*args, **kwargs):
                    clock[0] = cutoff if boundary == "expired" else 100.0
                    raise primary

                def deny_temporary_unlink(path, *args, **kwargs):
                    if path == temporary:
                        unlinks.append(path)
                        raise PermissionError("Constructed quality temporary unlink failure")
                    return original_unlink(path, *args, **kwargs)

                class ReceiptStream:
                    def __init__(stream, actual):
                        stream.actual = actual

                    def __enter__(stream):
                        stream.actual.__enter__()
                        return stream

                    def __exit__(stream, *args):
                        return stream.actual.__exit__(*args)

                    def write(stream, value):
                        written = stream.actual.write(value)
                        if boundary == "expires_after_write":
                            clock[0] = cutoff
                        return written

                    def flush(stream):
                        flushes.append(clock[0])
                        return stream.actual.flush()

                    def fileno(stream):
                        return stream.actual.fileno()

                def observe_open(path, *args, **kwargs):
                    actual = original_open(path, *args, **kwargs)
                    return ReceiptStream(actual) if path == receipt_path else actual

                def observe_json(path, value, **kwargs):
                    admissions.append((path, copy.deepcopy(value), kwargs.get("deadline"), clock[0]))
                    return original_json(path, value, **kwargs)

                physical = SimpleNamespace(close=lambda: closed.append("physical"))
                with ExitStack() as patches:
                    verify = patches.enter_context(patch.object(self.api, "_verify_snapshot"))
                    patches.enter_context(patch.object(self.api, "_iter_sam", return_value=source_records()))
                    patches.enter_context(patch.object(self.api, "_source_sam_proof",
                        return_value=(Counter(), Counter(), Counter({b"constructed-recovery": 1}))))
                    reader = patches.enter_context(patch.object(self.api, "_BgzfReader", return_value=physical))
                    header_read = patches.enter_context(patch.object(self.api, "_bam_header", side_effect=fail_header))
                    patches.enter_context(patch.object(Path, "unlink", new=deny_temporary_unlink))
                    patches.enter_context(patch.object(self.api.time, "monotonic", side_effect=lambda: clock[0]))
                    patches.enter_context(patch.object(self.api, "_private_json", side_effect=observe_json))
                    patches.enter_context(patch.object(self.api, "open", new=observe_open, create=True))
                    sync = patches.enter_context(patch.object(self.api.os, "fsync", wraps=original_sync))
                    with self.assertRaises(self.api._Failure) as caught:
                        self.api._restore_sam_quality_sentinels(
                            snapshot, contigs=CONTIGS, read_group=RG, sam_path=work / "source.sam",
                            bam_path=work / "alignment.bam", deadline=cutoff)

                self.assertIs(caught.exception, primary)
                self.assertEqual(primary.code, "truncated_output")
                verify.assert_called_once_with(snapshot, cutoff)
                reader.assert_called_once_with(work / "alignment.bam", cutoff)
                self.assertEqual(header_read.call_count, 1)
                self.assertEqual((closed, unlinks), (["physical"], [temporary]))
                self.assertEqual(temporary.read_bytes(), b"")
                self.assertFalse((work / "result.json").exists())
                self.assertFalse((work / "terminal.json").exists())
                self.assertIn("temporary_unlink: PermissionError", primary.__notes__)
                if boundary == "expired":
                    self.assertEqual(admissions, [])
                    self.assertFalse(receipt_path.exists())
                    self.assertEqual(flushes, [])
                    sync.assert_not_called()
                else:
                    self.assertEqual(len(admissions), 1)
                    path, receipt, deadline, admitted_at = admissions[0]
                    self.assertEqual((path, deadline, admitted_at), (receipt_path, cutoff, 100.0))
                    self.assertEqual((receipt["status"], receipt["initiating_diagnostic"]),
                                     ("FAIL", "truncated_output"))
                    self.assertEqual(receipt["cleanup_failure"]["stage"], "temporary_unlink")
                    self.assertEqual(receipt_path.read_bytes(), canonical(receipt) + b"\n")
                    if boundary == "admitted":
                        self.assertEqual(flushes, [100.0])
                        self.assertEqual(sync.call_count, 1)
                    else:
                        self.assertEqual(clock[0], cutoff)
                        self.assertEqual(flushes, [])
                        sync.assert_not_called()
                        self.assertIn("cleanup_receipt: _Failure", primary.__notes__)

    def test_recorded_nonzero_exit_refuses_before_output_sync(self):
        # Queue captures its timeout clock at import; initialize it before
        # the product clock is frozen for these constructed cases.
        importlib.import_module("queue")
        original_open = Path.open
        original_sync = self.api.os.fsync
        original_store = self.api._store_command_receipt
        original_output_owner = self.api._NativeOutputOwner
        cases = ((-signal.SIGXCPU, False), (-signal.SIGXFSZ, False),
                 (7, False), (0, False), (-signal.SIGXCPU, True))
        for ordinal, (exit_code, prior_deadline) in enumerate(cases):
            with self.subTest(recorded_exit=exit_code, prior_deadline=prior_deadline):
                work = self.work / ("recorded-exit-" + str(ordinal))
                work.mkdir()
                stdout_path, stderr_path = work / "stdout", work / "stderr"
                clock, consumed = [100.0], [False]
                waits, signals, closed, output_operations, probes, saved = [], [], [], [], [], []
                output_owners = []
                pid = 42001  # A mock identity; every process-facing operation is intercepted.
                status = exit_code << 8 if exit_code >= 0 else -exit_code
                usage = SimpleNamespace(ru_maxrss=0, ru_utime=0, ru_stime=0)
                stdout = SimpleNamespace(fileno=lambda: 501, close=lambda: closed.append("stdout"))
                stderr = SimpleNamespace(fileno=lambda: 502, close=lambda: closed.append("stderr"))
                proc = SimpleNamespace(pid=pid, stdout=stdout, stderr=stderr, returncode=None)

                def peek(kind, target, options):
                    self.assertEqual((kind, target, options),
                                     (os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT))
                    self.assertFalse(consumed[0], "Observed the numeric child after its final wait")
                    return SimpleNamespace(si_pid=pid, si_status=abs(exit_code),
                                           si_code=os.CLD_EXITED if exit_code >= 0 else os.CLD_KILLED)

                def census(target):
                    self.assertEqual(target, pid)
                    self.assertFalse(consumed[0], "Scanned the numeric group after its final wait")
                    return 0, 0, [pid]

                def signal_group(target, sig):
                    self.assertEqual((target, sig), (pid, signal.SIGKILL))
                    self.assertFalse(consumed[0], "Signaled the numeric group after its final wait")
                    signals.append((target, sig))

                def consume(target, options):
                    self.assertEqual((target, options), (pid, os.WNOHANG))
                    self.assertFalse(consumed[0], "Repeated the consuming wait")
                    consumed[0] = True
                    waits.append(target)
                    if prior_deadline:
                        clock[0] = 105.0
                    return target, status, usage

                class OutputStream:
                    def __init__(stream, path, actual):
                        stream.path, stream.actual = path, actual

                    def __enter__(stream):
                        stream.actual.__enter__()
                        return stream

                    def __exit__(stream, *args):
                        return stream.actual.__exit__(*args)

                    def write(stream, value):
                        return stream.actual.write(value)

                    def flush(stream):
                        output_operations.append(("flush", stream.path.name))
                        return stream.actual.flush()

                    def fileno(stream):
                        return stream.actual.fileno()

                    def close(stream):
                        return stream.actual.close()

                def finish_output_owner(owner):
                    owner.stop()
                    self.assertTrue(owner.done.wait(1),
                                    "The constructed output owner must finish before patches are restored")
                    owner.thread.join(timeout=1)
                    self.assertFalse(owner.thread.is_alive())

                def observe_output_owner(*args, **kwargs):
                    owner = original_output_owner(*args, **kwargs)
                    output_owners.append(owner)
                    patches.callback(finish_output_owner, owner)
                    return owner

                def observe_open(path, *args, **kwargs):
                    actual = original_open(path, *args, **kwargs)
                    if path in (stdout_path, stderr_path):
                        probe = OutputStream(path, actual)
                        probes.append(probe)
                        return probe
                    return actual

                def observe_sync(fd):
                    for probe in probes:
                        if not probe.actual.closed and fd == probe.actual.fileno():
                            output_operations.append(("fsync", probe.path.name))
                            if exit_code != 0 or prior_deadline:
                                raise OSError("Constructed sync failure after a known refusal")
                            break
                    return original_sync(fd)

                def observe_receipt(path, receipt, deadline):
                    try:
                        return original_store(path, receipt, deadline)
                    finally:
                        saved.append((path, copy.deepcopy(receipt), deadline))

                expected = ("deadline_exceeded" if prior_deadline else "resource_limit_exceeded"
                            if exit_code in (-signal.SIGXCPU, -signal.SIGXFSZ)
                            else "native_execution_failed" if exit_code else None)
                with ExitStack() as patches:
                    launch = patches.enter_context(patch.object(self.api, "_launch_native", return_value=proc))
                    patches.enter_context(patch.object(self.api, "_NativeOutputOwner",
                                                      side_effect=observe_output_owner))
                    selector_factory = patches.enter_context(patch.object(self.api.selectors, "DefaultSelector"))
                    selector = selector_factory.return_value.__enter__.return_value
                    selector.select.side_effect = [[]]
                    selector.get_map.return_value = {}
                    blocking = patches.enter_context(patch.object(self.api.os, "set_blocking"))
                    patches.enter_context(patch.object(self.api.os, "pidfd_open",
                        side_effect=OSError(errno.EINVAL, "Constructed supervisor has no kernel child")))
                    patches.enter_context(patch.object(self.api.os, "waitid", side_effect=peek))
                    patches.enter_context(patch.object(self.api.os, "wait4", side_effect=consume))
                    patches.enter_context(patch.object(self.api.os, "waitpid",
                        side_effect=AssertionError("No real child wait is permitted")))
                    patches.enter_context(patch.object(self.api.os, "fork",
                        side_effect=AssertionError("No real child launch is permitted")))
                    patches.enter_context(patch.object(subprocess, "Popen",
                        side_effect=AssertionError("No real subprocess launch is permitted")))
                    patches.enter_context(patch.object(self.api, "_signal_group", side_effect=signal_group))
                    patches.enter_context(patch.object(self.api, "_group_usage", side_effect=census))
                    patches.enter_context(patch.object(self.api.signal, "getsignal", return_value=signal.SIG_DFL))
                    patches.enter_context(patch.object(self.api.signal, "pidfd_send_signal",
                        side_effect=AssertionError("No real child descriptor signal is permitted")))
                    patches.enter_context(patch.object(self.api, "_wait_terminal_pidfd",
                        side_effect=AssertionError("No real child descriptor wait is permitted")))
                    patches.enter_context(patch.object(self.api.os, "kill",
                        side_effect=AssertionError("No real process signal is permitted")))
                    patches.enter_context(patch.object(self.api.os, "killpg",
                        side_effect=AssertionError("No real process-group signal is permitted")))
                    patches.enter_context(patch.object(self.api.os, "read",
                        side_effect=AssertionError("Constructed terminal streams have no readable descriptor")))
                    patches.enter_context(patch.object(self.api.time, "monotonic", side_effect=lambda: clock[0]))
                    patches.enter_context(patch.object(Path, "open", new=observe_open))
                    patches.enter_context(patch.object(self.api.os, "fsync", side_effect=observe_sync))
                    patches.enter_context(patch.object(self.api, "_store_command_receipt", side_effect=observe_receipt))
                    arguments = dict(cwd=work, deadline=130.0, limits=self.small_limits(wall=5),
                                     stdout_path=stdout_path, stderr_path=stderr_path)
                    if expected is None:
                        returned = self.api._run_native([sys.executable, "-c", "pass"], **arguments)
                    else:
                        with self.assertRaises(self.api._Failure) as caught:
                            self.api._run_native([sys.executable, "-c", "pass"], **arguments)
                        self.assertEqual(caught.exception.code, expected)

                launch.assert_called_once()
                self.assertEqual(len(output_owners), 1)
                self.assertTrue(output_owners[0].done.is_set())
                self.assertTrue(output_owners[0].resources_closed)
                self.assertEqual(waits, [pid])
                self.assertEqual(signals, [(pid, signal.SIGKILL)])
                self.assertEqual(closed, ["stdout", "stderr"])
                self.assertEqual([call.args for call in blocking.call_args_list], [(501, False), (502, False)])
                self.assertEqual(selector.select.call_count, 1, "Constructed terminal control must finish in one monitor turn")
                self.assertEqual(len(saved), 1)
                path, receipt, deadline = saved[0]
                self.assertEqual((path, deadline, receipt["exit_code"]),
                                 (work / "stdout.receipt.json", 105.0, exit_code))
                self.assertNotIn("cleanup_failure", receipt)
                self.assertFalse((work / "result.json").exists())
                self.assertFalse((work / "terminal.json").exists())
                if expected is None:
                    self.assertEqual(output_operations,
                                     [("flush", "stdout"), ("flush", "stderr"),
                                      ("fsync", "stdout"), ("fsync", "stderr")])
                    self.assertEqual(returned, receipt)
                    self.assertEqual(receipt["status"], "PASS")
                else:
                    self.assertEqual(output_operations, [])
                    self.assertEqual((receipt["status"], receipt["diagnostic"]), ("FAIL", expected))
                if prior_deadline:
                    self.assertEqual(clock[0], deadline)
                    self.assertFalse(path.exists())
                else:
                    self.assertEqual(json.loads(path.read_bytes()), receipt)

    def test_refusal_receipt_persistence_requires_remaining_budget(self):
        receipt = {"status": "FAIL", "diagnostic": "deadline_exceeded", "exit_code": None}
        for clock in (105., 106., OSError("Constructed unavailable refusal clock")):
            with self.subTest(clock=clock), \
                    patch.object(self.api.time, "monotonic", side_effect=[clock]), \
                    patch.object(self.api, "_private_json",
                                 side_effect=AssertionError("Expired refusal started JSON storage")) as store, \
                    patch.object(self.api.os, "fsync",
                                 side_effect=AssertionError("Expired refusal started fsync")) as sync:
                path = self.work / "expired.receipt.json"
                self.api._store_command_receipt(path, dict(receipt), 105.)
                store.assert_not_called()
                sync.assert_not_called()
                self.assertFalse(path.exists())

        original_private_json = self.api._private_json
        for status in ("FAIL", "PASS"):
            path = self.work / (status.lower() + ".receipt.json")
            value = dict(receipt, status=status)
            with self.subTest(remaining_budget_status=status), \
                    patch.object(self.api.time, "monotonic", return_value=100.), \
                    patch.object(self.api, "_private_json", wraps=original_private_json) as store, \
                    patch.object(self.api.os, "fsync", wraps=os.fsync) as sync:
                self.api._store_command_receipt(path, value, 105.)
            self.assertEqual(json.loads(path.read_bytes()), value)
            self.assertEqual(store.call_count, 1)
            self.assertGreaterEqual(sync.call_count, 1)

        # A tiny constructed stream isolates the changed close-precedence
        # boundary. No native work or resource-pressure scenario is involved.
        for body_error in (None, self.api._Failure("deadline_exceeded"),
                           KeyboardInterrupt("Constructed receipt cancellation"),
                           SystemExit("Constructed receipt cancellation")):
            with self.subTest(receipt_close_precedence=type(body_error).__name__):
                close_error = OSError("Constructed receipt close failure")
                writes, exits, closes, flushes = [], [], [], []

                class TinyStream:
                    def __enter__(stream):
                        return stream

                    def __exit__(stream, kind, error, traceback):
                        exits.append((kind, error))
                        stream.close()

                    def write(stream, value):
                        writes.append(bytes(value))
                        if body_error is not None:
                            raise body_error
                        return len(value)

                    def flush(stream):
                        flushes.append(True)

                    def fileno(stream):
                        return 71

                    def close(stream):
                        closes.append(True)
                        raise close_error

                expected = close_error if body_error is None else body_error
                path = self.work / "constructed-close.receipt.json"
                value = {"status": "FAIL"}
                with patch.object(self.api, "open", return_value=TinyStream(), create=True) as opened, \
                        patch.object(self.api.time, "monotonic", return_value=100.), \
                        patch.object(self.api.os, "fsync") as sync, \
                        self.assertRaises(type(expected)) as caught:
                    self.api._private_json(path, value, deadline=105.)
                self.assertIs(caught.exception, expected)
                self.assertEqual(writes, [canonical(value) + b"\n"])
                self.assertEqual(exits, [(None, None)] if body_error is None else [(type(body_error), body_error)])
                self.assertEqual(closes, [True])
                self.assertEqual(flushes, [True] if body_error is None else [])
                self.assertEqual(opened.call_args.args, (path, "wb"))
                self.assertEqual(opened.call_args.kwargs["buffering"], 0)
                self.assertEqual(expected.__notes__, ["private_json.close: OSError"])
                if body_error is None:
                    sync.assert_called_once_with(71)
                else:
                    sync.assert_not_called()
                self.assertFalse(path.exists())

    def test_alignment_snapshot_deadline_skips_refusal_schema_and_storage(self):
        r1, r2 = fixture_pair()
        profiles = self.api._load_profiles()
        workspace = self.work / "expired-snapshot"
        workspace.mkdir()
        clock, schema_reads = [100.], []
        failure = self.api._Failure("deadline_exceeded")
        original_read = self.api._read_bounded

        def schema_read(*args, **kwargs):
            self.assertLess(clock[0], 105., "Refusal reread a schema after its shared cutoff")
            schema_reads.append(args[0])
            return original_read(*args, **kwargs)

        def snapshot_refusal(left, right, profile, work, deadline):
            self.assertEqual((left, right, work, deadline), (r1, r2, workspace, 105.))
            clock[0] = deadline
            raise failure

        with patch.object(self.api.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(self.api, "_load_profiles", return_value=profiles), \
                patch.object(self.api, "_workspace", return_value=workspace), \
                patch.object(self.api, "_read_bounded", side_effect=schema_read), \
                patch.object(self.api, "_validate_export", wraps=self.api._validate_export) as validate, \
                patch.object(self.api, "_snapshot_inputs", side_effect=snapshot_refusal), \
                patch.object(self.api, "_observe_resources",
                             side_effect=AssertionError("Expired snapshot reached native resource observation")), \
                patch.object(self.api, "_save_terminal",
                             side_effect=AssertionError("Expired refusal started result or seal persistence")) as save, \
                patch.object(self.api, "_private_json",
                             side_effect=AssertionError("Expired refusal started diagnostic storage")) as store, \
                patch.object(self.api, "_refusal", wraps=self.api._refusal) as refuse:
            result = self.api.align_paired_fastq(
                r1, r2, bound_profile(r1, r2), execution_profile=execution_profile(),
                resources=self.unused_resources(), timeout_seconds=5)
        self.assertFalse(result.is_valid)
        self.assertEqual(result.artifacts, ())
        self.assertEqual(result.to_dict()["canonical_payload"]["diagnostics"], [{"code": "deadline_exceeded"}])
        self.assertEqual(validate.call_count, 1, "Only initial schema admission is allowed")
        self.assertTrue(schema_reads)
        self.assertIs(refuse.call_args.kwargs["initiating_error"], failure)
        self.assertFalse(refuse.call_args.kwargs["validate_export"])
        save.assert_not_called()
        store.assert_not_called()
        self.assertEqual(list(workspace.iterdir()), [])

    def test_launch_interruptions_preserve_birth_custody_before_return(self):
        def exercise(stage):
            self._outcome = None
            work = self.work / ("birth-handoff-" + stage)
            work.mkdir()
            first = (SystemExit("interrupted post-spawn result check") if stage == "post-spawn"
                     else KeyboardInterrupt("interrupted caller assignment"))
            births, events, group_signals, direct_signals = [], [], [], []
            real_launch, real_require = self.api._launch_native, self.api._require
            real_send, real_wait, real_close = signal.pidfd_send_signal, self.api._wait_terminal_pidfd, os.close
            real_waitid = os.waitid
            injected = [False]

            def spawn(cwd, argv, env, stdin_fd, out, err, status, keep, count, result):
                hold_r, hold_w = os.pipe()
                pid = os.fork()
                if pid == 0:
                    try:
                        real_close(hold_w)
                        os.read(hold_r, 1)
                    finally:
                        os._exit(74)
                real_close(hold_r)
                birth = {"pid": pid, "hold": hold_w, "pin": None, "witness": None}
                births.append(birth)
                birth["pin"] = os.pidfd_open(pid)
                birth["witness"] = os.dup(birth["pin"])
                result[0], result[1] = pid, birth["pin"]
                return 0

            def require(condition, code):
                if stage == "post-spawn" and births and code == "executor_unavailable" and not injected[0]:
                    injected[0] = True
                    raise first
                return real_require(condition, code)

            def launch(*args, **kwargs):
                child = real_launch(*args, **kwargs)
                if stage == "caller-handoff":
                    self.assertIs(kwargs["birth_owner"][0][0], child)
                    injected[0] = True
                    raise first
                return child

            def send(fd, sig, info=None, flags=0):
                if sig:
                    direct_signals.append((fd, sig, flags))
                return real_send(fd, sig, info, flags)

            def wait(pin, pid, options):
                observed = real_wait(pin, pid, options)
                if observed[0]:
                    events.append(("reaped", observed[0]))
                return observed

            def close(fd):
                if births and fd == births[0]["pin"] and not any(event[0] == "pin-close" for event in events):
                    events.append(("pin-close", births[0]["pid"]))
                return real_close(fd)

            try:
                with patch.object(self.api, "_load_native_spawn", return_value=spawn), \
                        patch.object(self.api, "_require", side_effect=require), \
                        patch.object(self.api, "_launch_native", side_effect=launch), \
                        patch.object(self.api, "_wait_terminal_pidfd", side_effect=wait), \
                        patch.object(signal, "pidfd_send_signal", side_effect=send), \
                        patch.object(os, "close", side_effect=close), \
                        patch.object(self.api, "_signal_group", side_effect=lambda *args: group_signals.append(args)):
                    with self.assertRaises(type(first)) as caught:
                        self.api._run_native(
                            [sys.executable, "-I", "-c", "pass"], cwd=work,
                            deadline=time.monotonic() + 5, limits=self.small_limits(),
                            stdout_path=work / "out", stderr_path=work / "err")
                self.assertIs(caught.exception, first)
                self.assertTrue(injected[0])
                self.assertEqual(len(births), 1)
                birth = births[0]
                self.assertEqual(group_signals, [])
                self.assertEqual(direct_signals, [(birth["pin"], signal.SIGKILL, 0)])
                self.assertEqual(events, [("reaped", birth["pid"]), ("pin-close", birth["pid"])])
                with self.assertRaises(ChildProcessError):
                    real_waitid(os.P_PIDFD, birth["witness"], os.WEXITED | os.WNOHANG | os.WNOWAIT)
            finally:
                for birth in births:
                    try:
                        if birth["witness"] is not None:
                            try:
                                real_send(birth["witness"], signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                        else:
                            os.kill(birth["pid"], signal.SIGKILL)
                        try:
                            self.assertIsNotNone(_fixture_wait(birth["pid"], time.monotonic() + 2))
                        except ChildProcessError:
                            pass
                    finally:
                        real_close(birth["hold"])
                        if birth["witness"] is not None:
                            real_close(birth["witness"])

        for stage in ("post-spawn", "caller-handoff"):
            with self.subTest(birth_interruption=stage):
                self.assertEqual(_run_fixture_watchdog(lambda: exercise(stage), budget=10), ("pass", 0))

    def test_failure_cleanup_preserves_first_cancellation_and_closes_both_owners(self):
        refusal = lambda: self.api._Failure("input_identity_changed")
        for initial, first, second, expected in (
            (refusal(), OSError(), KeyboardInterrupt(), 2),
            (refusal(), SystemExit(), KeyboardInterrupt(), 1),
            (KeyboardInterrupt(), SystemExit(), OSError(), 0),
            (refusal(), OSError(), ValueError(), None),
        ):
            with self.subTest(initial=type(initial), first=type(first), second=type(second)):
                closed = []
                def owner(name, error):
                    def close():
                        closed.append(name)
                        raise error
                    return SimpleNamespace(close=close)
                r1, r2 = fixture_pair()
                with ExitStack() as stack:
                    for name, value in (("_snapshot_inputs", owner("snapshot", first)),
                                        ("_read_group", {}), ("_observe_resources", owner("resources", second))):
                        stack.enter_context(patch.object(self.api, name, return_value=value))
                    stack.enter_context(patch.object(self.api, "_verify_snapshot", side_effect=initial))
                    def align():
                        return self.api.align_paired_fastq(r1, r2, bound_profile(r1, r2),
                            execution_profile=execution_profile(), resources=self.unused_resources())
                    if expected is None:
                        result = align()
                        self.assertEqual(result.to_dict()["canonical_payload"]["diagnostics"],
                                         [{"code": "input_identity_changed"}])
                    else:
                        cancellation = (initial, first, second)[expected]
                        with self.assertRaises(type(cancellation)) as caught:
                            align()
                        self.assertIs(caught.exception, cancellation)
                self.assertEqual(closed, ["snapshot", "resources"])

    def public_refusal(self, r1, r2, profile, code):
        with patch.object(self.api, "_run_native", side_effect=AssertionError("Native execution must not occur")):
            result = self.api.align_paired_fastq(
                r1, r2, profile, execution_profile=execution_profile(), resources=self.unused_resources(),
            )
        self.assertFalse(result.is_valid)
        self.assertEqual(result.artifacts, ())
        payload = result.to_dict()
        self.assertEqual(payload["canonical_status"], "INVALID")
        self.assertEqual(payload["availability"], "AVAILABLE")
        self.assertIsNone(payload["canonical_payload"]["accepted_alignment"])
        self.assertEqual(payload["canonical_payload"]["diagnostics"], [{"code": code}])
        self.assertEqual(payload["raw_artifact_refs"], [])
        serialized = canonical(payload)
        self.assertNotIn(str(self.work).encode(), serialized)
        self.assertNotIn(b"SYNTHALIGN:", serialized)
        return result


    def constructed_runtime_fixture(self):
        """Bind fixture-owned bytes for supervision controls that never execute them."""
        import fcntl

        def identity(data):
            return {"sha256": digest(data), "size_bytes": len(data)}

        def sealed(data):
            fd = os.memfd_create("constructed-runtime", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
            self.addCleanup(os.close, fd)
            self.assertEqual(os.write(fd, data), len(data))
            seals = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
            fcntl.fcntl(fd, fcntl.F_ADD_SEALS, seals)
            os.lseek(fd, 0, os.SEEK_SET)
            return fd

        loader, executable = b"constructed loader", b"constructed executable"
        libraries = ({"soname": "ld-linux-x86-64.so.2", **identity(loader)},
                     {"soname": "libc.so.6", **identity(b"constructed libc")})
        return self.api._RuntimeGuard(sealed(loader), sealed(executable), identity(executable), libraries,
                                      digest(canonical(libraries)))

    pinned_runtime_paths = {
        "ld-linux-x86-64.so.2": Path("/lib64/ld-linux-x86-64.so.2"),
        "libc.so.6": Path("/lib/x86_64-linux-gnu/libc.so.6"),
    }

    def require_pinned_runtime(self):
        profile = json.loads((ROOT / "resources/executor-profiles/bwa-mem2-2.3-sse41-samtools-1.25-v1.json").read_text())
        wanted = {row["soname"]: row for row in profile["runtime_libraries"]}
        self.assertEqual((os.uname().sysname, os.uname().machine), ("Linux", "x86_64"),
                         "The live runtime qualification requires Linux x86-64")
        for name, path in self.pinned_runtime_paths.items():
            expected = wanted[name]
            try:
                self.api._verify_file_identity(path.resolve(strict=True), expected["sha256"], expected["size_bytes"],
                                               time.monotonic() + 10, "executor_identity_mismatch")
            except (OSError, self.api._Failure) as error:
                self.fail(f"Live runtime qualification requires {path} with SHA-256 {expected['sha256']}: {error}")
        return wanted

    def pinned_runtime_fixture(self, wanted, name="true"):
        """Use the production loader and library pins for the live runtime controls."""
        self.assertIn(name, ("true", "sleep"))
        executable = Path("/usr/bin", name).resolve(strict=True)
        executable_bytes = executable.read_bytes()
        identity = {"sha256": digest(executable_bytes), "size_bytes": len(executable_bytes)}
        loader = self.pinned_runtime_paths["ld-linux-x86-64.so.2"].resolve(strict=True)
        loader_fd, _ = self.api._sealed_copy(loader, wanted["ld-linux-x86-64.so.2"], time.monotonic() + 10)
        self.addCleanup(os.close, loader_fd)
        executable_fd, _ = self.api._sealed_copy(executable, identity, time.monotonic() + 10)
        self.addCleanup(os.close, executable_fd)
        libraries = tuple(wanted[name] for name in ("ld-linux-x86-64.so.2", "libc.so.6"))
        return self.api._RuntimeGuard(loader_fd, executable_fd, identity, libraries,
                                      digest(canonical(libraries)))

    def run_runtime_fixture(self, guard, *, label="runtime", wall=5, arguments=()):
        self.counter += 1
        work = self.work / f"{label}-{self.counter}"
        work.mkdir()
        value = self.api._run_native(
            [f"/proc/self/fd/{guard.executable_fd}", *arguments], cwd=work,
            deadline=time.monotonic() + wall, limits=self.small_limits(wall=wall),
            stdout_path=work / "child.stdout", stderr_path=work / "child.stderr",
            runtime_guard=guard, execution_role="SCIENTIFIC_EXECUTOR",
            cpu=min(os.sched_getaffinity(0)))
        return value, work

    def test_snapshot_close_keeps_first_cancellation_and_closes_all_fds(self):
        first = OSError("first close failed")
        interrupt = KeyboardInterrupt()
        exit_request = SystemExit(7)
        for failures, expected in (
                ((first, interrupt), interrupt), ((first, exit_request), exit_request),
                ((exit_request, interrupt), exit_request), ((first, OSError()), first)):
            with self.subTest(errors=[type(e).__name__ for e in failures]):
                snapshot = object.__new__(self.api._InputSnapshot)
                snapshot.fds = (31, 32)
                with patch.object(self.api.os, "close", side_effect=list(failures)) as close:
                    with self.assertRaises(type(expected)) as caught:
                        snapshot.close()
                    self.assertIs(caught.exception, expected)
                    snapshot.close()
                    self.assertEqual([c.args for c in close.call_args_list], [(31,), (32,)])

    def check_owner_close_precedence(self, make_owner, stage):
        cases = (
            ((OSError(), KeyboardInterrupt(), SystemExit(7)), 1),
            ((OSError(), SystemExit(7), KeyboardInterrupt()), 1),
            ((KeyboardInterrupt(), SystemExit(7), OSError()), 0),
            ((OSError(), ValueError(), OSError()), 0),
        )
        for failures, index in cases:
            with self.subTest(errors=[type(error).__name__ for error in failures]):
                expected = failures[index]
                expected.add_note("earlier observation")
                owner = make_owner()
                with patch.object(self.api.os, "close", side_effect=failures) as close_fd:
                    with self.assertRaises(type(expected)) as caught:
                        owner.close()
                    self.assertIs(caught.exception, expected)
                    owner.close()
                self.assertEqual([call.args for call in close_fd.call_args_list], [(31,), (32,), (33,)])
                self.assertEqual(expected.__notes__, ["earlier observation"] +
                                 [stage + ": " + type(error).__name__ for error in failures])

    def test_runtime_trace_close_preserves_first_cancellation(self):
        # The constructed guard carries its own identities even on hosts whose
        # loader and libc differ from the pinned qualification environment.
        import fcntl
        with patch.object(self.api, "_sealed_copy", side_effect=AssertionError("unexpected host runtime binding")):
            guard = self.constructed_runtime_fixture()
        self.assertNotEqual(guard.loader_fd, guard.executable_fd)
        for fd, expected in ((guard.loader_fd, guard.libraries[0]), (guard.executable_fd, guard.executable)):
            size = os.fstat(fd).st_size
            self.assertEqual((size, digest(os.pread(fd, size, 0))), (expected["size_bytes"], expected["sha256"]))
            seals = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
            self.assertEqual(fcntl.fcntl(fd, fcntl.F_GET_SEALS) & seals, seals)

        def make_trace():
            trace = object.__new__(self.api._RuntimeTrace)
            trace.images = {role: (fd, None, None) for role, fd in
                            (("executable", 31), ("loader", 32), ("library", 33), ("alias", 32))}
            return trace

        self.check_owner_close_precedence(make_trace, "_RuntimeTrace.close")

    def test_observed_resources_close_preserves_first_cancellation(self):
        def make_resources():
            guard = SimpleNamespace(loader_fd=33)
            return self.api._ObservedResources((), {}, {}, (), self.work, (31, 32),
                                               runtime_guards={"bwa": guard, "samtools": guard})

        self.check_owner_close_precedence(make_resources, "_ObservedResources.close")

    def test_index_view_close_preserves_first_cancellation(self):
        def make_view():
            members = (('first', 31, {}), ('alias', 31, {}))
            return self.api._IndexView(self.work, 33, 32, (), (), members, {}, retired=True)

        self.check_owner_close_precedence(make_view, '_IndexView.close')
        for retire_error, close_error, winner in ((OSError(), SystemExit(7), 'close'),
                                                 (KeyboardInterrupt(), SystemExit(7), 'retire')):
            with self.subTest(retire=type(retire_error).__name__):
                view = make_view()
                observed = self.api._ObservedResources((), {}, {}, (), self.work, (34,), index_view=view)
                expected = close_error if winner == 'close' else retire_error
                with patch.object(view, 'retire', side_effect=retire_error), \
                     patch.object(self.api.os, 'close', side_effect=[close_error, None, None, None]) as close:
                    with self.assertRaises(type(expected)) as caught:
                        observed.close()
                    self.assertIs(caught.exception, expected)
                    observed.close()
                    view.close()
                self.assertEqual([call.args for call in close.call_args_list], [(31,), (32,), (33,), (34,)])
                self.assertIn('_IndexView.retire: '+type(retire_error).__name__, expected.__notes__)
                self.assertIn('_ObservedResources.index_close: '+type(expected).__name__, expected.__notes__)

    def test_receipt_storage_preserves_an_earlier_cancellation(self):
        importlib.import_module("queue")
        for early in (True,False):
            with self.subTest(early=early), tempfile.TemporaryDirectory() as d:
                w=Path(d).resolve()
                original=SystemExit(7) if early else self.api._Failure("deadline_exceeded")
                storage=KeyboardInterrupt()
                with patch.object(self.api,"_launch_native",side_effect=original), \
                     patch.object(self.api,"_private_json",side_effect=storage):
                    with self.assertRaises(SystemExit if early else KeyboardInterrupt) as caught:
                        self.run_mocked_native([sys.executable,"-B","-c","pass"],cwd=w,deadline=time.monotonic()+5,
                            limits=self.small_limits(),stdout_path=w/"out",stderr_path=w/"err")
                self.assertIs(caught.exception,original if early else storage)
                if early:
                    self.assertIn("_run_native.receipt: KeyboardInterrupt",original.__notes__)

    def test_traced_retirement_survives_interrupted_pause(self):
        importlib.import_module("queue")
        receipts = self.capture_command_receipts()
        class Guard:
            executable_fd, loader_fd = 71, 72

        pid = 42001
        usage = SimpleNamespace(ru_maxrss=0, ru_utime=0, ru_stime=0)
        for window in ('available', 'expired', 'oversleep', 'lost-status', 'long-pass'):
            with self.subTest(window=window), ExitStack() as mocks:
                work = self.work / ('trace-retirement-' + window)
                work.mkdir()
                trace = self.api._RuntimeTrace.__new__(self.api._RuntimeTrace)
                workers = {pid+1} if window == 'long-pass' else set()
                trace.tids, trace.owned_tids = set(workers), set(workers)
                trace.leader_exit, trace.leader_usage = None, None
                mocks.enter_context(patch.object(trace, 'receipt', return_value={}))
                mocks.enter_context(patch.object(trace, 'close'))
                mocks.enter_context(patch.object(self.api, '_RuntimeGuard', Guard))
                mocks.enter_context(patch.object(self.api, '_RuntimeTrace', return_value=trace))
                mocks.enter_context(patch.object(os, "pidfd_open", side_effect=ProcessLookupError))
                mocks.enter_context(patch.object(self.api.fcntl, 'fcntl', return_value=255))
                primary = KeyboardInterrupt()
                clock, pauses, waits = [100], [], []
                def pause(delay):
                    pauses.append(delay)
                    if len(pauses) == 1:
                        clock[0] = 105 if window == 'expired' else 104.9996 if window == 'oversleep' else 101
                        raise primary
                    self.assertEqual(len(pauses), 2)
                    if window == 'oversleep':
                        self.assertAlmostEqual(delay, 0.0004)
                        clock[0] = 105.1
                        return
                    raise SystemExit(2)
                def wait(target, options, **_options):
                    self.assertLessEqual(clock[0], 105, 'started a new wait after cutoff')
                    waits.append(target)
                    self.assertIn(target, {pid, -pid} | workers)
                    self.assertEqual(options, os.WNOHANG | trace._WALL)
                    if window in ('lost-status', 'long-pass'):
                        if len(waits) == 1:
                            raise primary
                        if window == 'lost-status':
                            raise ChildProcessError  # No status available after interruption.
                        self.assertEqual(target, -pid)
                        clock[0] = 105.1  # This wait consumed the leader status before returning.
                        return pid, signal.SIGKILL, usage
                    if len(pauses) < 2:
                        return 0, 0, None
                    self.assertEqual(target, -pid)
                    if trace.leader_exit is None:
                        return pid, signal.SIGKILL, usage
                    raise ChildProcessError
                def fail_setup():
                    raise self.api._Failure('deadline_exceeded')
                stream = SimpleNamespace(fileno=fail_setup, close=lambda: None)
                child = SimpleNamespace(pid=pid, stdout=stream, stderr=stream)
                with patch.object(self.api, '_launch_native', return_value=child), \
                     patch.object(self.api, '_signal_group') as group_signal, \
                     patch.object(self.api.os, 'kill') as signal_tid, patch.object(trace, '_wait_owned', side_effect=wait), \
                     patch.object(self.api.time, 'monotonic', side_effect=lambda: clock[0]), \
                     patch.object(self.api.time, 'sleep', side_effect=pause), self.assertRaises(KeyboardInterrupt) as caught:
                    self.run_mocked_native(['/proc/self/fd/71'], cwd=work, deadline=105, limits=self.small_limits(),
                                         stdout_path=work/'out', stderr_path=work/'err', runtime_guard=Guard())
                self.assertIs(caught.exception, primary)
                receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                failure = receipt['cleanup_failure']
                group_signal.assert_called_once_with(pid, signal.SIGKILL)
                self.assertCountEqual([call.args for call in signal_tid.call_args_list],
                                      [(tid, signal.SIGKILL) for tid in {pid} | workers])
                self.assertEqual(failure['reaping_verified'], window == 'available')
                pending = [pid] if window in ('expired', 'oversleep') else sorted(workers)
                self.assertEqual(failure['remaining_tracee_ids'], pending)
                leader_seen = window in ('available', 'long-pass')
                self.assertEqual(failure['unreaped_leader_pid'], None if leader_seen else pid)
                self.assertEqual(receipt['exit_code'], -signal.SIGKILL if leader_seen else None)
                self.assertEqual(len(pauses), {'expired': 1, 'available': 2, 'oversleep': 2}.get(window, 0))

        # The trace cannot observe any other child before its leader is registered.
        for window in ('popen', 'before registration', 'partial registration'):
            with self.subTest(trace_handoff=window), ExitStack() as mocks:
                work = self.work / window
                work.mkdir()
                primary = KeyboardInterrupt(window)
                trace = self.api._RuntimeTrace.__new__(self.api._RuntimeTrace)
                trace.leader = trace.leader_exit = trace.leader_usage = None
                trace.tids, trace.owned_tids, trace.created_tracees = set(), set(), 0
                register = trace.start

                def interrupt(signum, frame):
                    raise primary

                def launch(*args, **kwargs):
                    if window == 'popen':
                        signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
                    return child

                def start(child_pid):
                    self.assertEqual(child_pid, pid)
                    if window == 'popen':
                        register(child_pid)
                        return
                    if window == 'partial registration':
                        trace.leader = child_pid
                        trace.tids.add(child_pid)
                        trace.owned_tids.add(child_pid)
                    raise primary

                stream = SimpleNamespace(fileno=self.fail, close=lambda: None)
                child = SimpleNamespace(pid=pid, stdout=stream, stderr=stream)
                previous = signal.signal(signal.SIGINT, interrupt)
                mocks.callback(signal.signal, signal.SIGINT, previous)
                mocks.enter_context(patch.object(self.api, '_RuntimeGuard', Guard))
                mocks.enter_context(patch.object(self.api.fcntl, 'fcntl', return_value=255))
                mocks.enter_context(patch.object(self.api, '_RuntimeTrace', return_value=trace))
                mocks.enter_context(patch.object(os, "pidfd_open", side_effect=ProcessLookupError))
                registered = mocks.enter_context(patch.object(trace, 'start', side_effect=start))
                mocks.enter_context(patch.object(trace, 'receipt', side_effect=lambda: {
                    'tracees_created': trace.created_tracees, 'remaining_tracees': len(trace.tids)}))
                mocks.enter_context(patch.object(trace, 'close'))
                mocks.enter_context(patch.object(self.api, '_launch_native', side_effect=launch))
                group = mocks.enter_context(patch.object(self.api, '_signal_group'))
                signal_tid = mocks.enter_context(patch.object(os, 'kill'))
                wait = mocks.enter_context(patch.object(trace, '_wait_owned', side_effect=[
                    (pid, signal.SIGKILL, usage), ChildProcessError()]))
                with self.assertRaises(KeyboardInterrupt) as caught:
                    self.run_mocked_native(['/proc/self/fd/71'], cwd=work, deadline=time.monotonic()+5,
                        limits=self.small_limits(), stdout_path=work/'out', stderr_path=work/'err',
                        runtime_guard=Guard())
                self.assertIs(caught.exception, primary)
                self.assertIs(signal.getsignal(signal.SIGINT), interrupt)
                registered.assert_called_once_with(pid)
                group.assert_called_once_with(pid, signal.SIGKILL)
                signal_tid.assert_called_once_with(pid, signal.SIGKILL)
                self.assertEqual([entry.args for entry in wait.call_args_list],
                                 [(-pid, os.WNOHANG | trace._WALL)] * 2)
                self.assertTrue(trace.retirement_verified)
                receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                self.assertEqual((receipt['status'], receipt['exit_code']), ('FAIL', -signal.SIGKILL))
                self.assertEqual(receipt['runtime_binding'], {'tracees_created': 1, 'remaining_tracees': 0})

    def test_traced_retirement_preserves_pause_cancellation_at_clock_checks(self):
        for interrupted_read, expired in ((1, False), (2, False), (1, True), (2, True), ("every", False)):
            with self.subTest(interrupted_read=interrupted_read, expired=expired):
                trace = self.api._RuntimeTrace.__new__(self.api._RuntimeTrace)
                trace.leader, trace.leader_exit, trace.tids = 42001, None, {42001}
                first, second = KeyboardInterrupt("pause"), SystemExit("clock")
                cutoff, now, reads = 105, 100, 0

                def clock():
                    nonlocal now, reads
                    if pause.called:
                        reads += 1
                        if interrupted_read == "every" or reads == interrupted_read:
                            self.assertLess(reads, 4, "unbounded retries of an interrupted clock")
                            if expired:
                                now = cutoff
                            raise second
                    return now

                def reap(end, *, time_left=None, on_cancel=None):
                    self.assertEqual(end, cutoff)
                    self.assertLess(now, cutoff)
                    if pause.called:
                        trace.tids.clear()
                        trace.leader_exit = -signal.SIGKILL
                        return True, True
                    return False, False

                with patch.object(self.api.time, "sleep", side_effect=first) as pause, \
                     patch.object(self.api.time, "monotonic", side_effect=clock), \
                     patch.object(self.api.os, "kill") as kill, patch.object(trace, "_reap_ready", side_effect=reap), \
                     self.assertRaises(KeyboardInterrupt) as caught:
                    trace.kill_and_reap(cutoff)
                self.assertIs(caught.exception, first)
                kill.assert_called_once_with(trace.leader, signal.SIGKILL)
                pause.assert_called_once()
                self.assertGreaterEqual(reads, 2)
                retired = not expired and interrupted_read != "every"
                self.assertEqual(trace.retirement_verified, retired)
                self.assertEqual(trace.tids, set() if retired else {trace.leader})
                self.assertEqual(trace.leader_exit, -signal.SIGKILL if retired else None)

    @_fixture_group_capable_pin()
    def test_untraced_retirement_resumes_interrupted_wait_and_pause(self):
        importlib.import_module("queue")
        receipts = self.capture_command_receipts()
        pid = 42001
        usage = SimpleNamespace(ru_maxrss=0, ru_utime=0, ru_stime=0)
        for origin in ('wait', 'pause'):
            for window in ('available', 'expired', 'oversleep'):
                with self.subTest(origin=origin, window=window):
                    work = self.work / (origin + window)
                    work.mkdir()
                    primary, secondary = KeyboardInterrupt(), SystemExit(2)
                    clock, waits, pauses, reaped = [100], [], [], []
                    def interrupt():
                        clock[0] = {'expired': 105, 'available': 101, 'oversleep': 104.996}[window]
                        raise primary
                    def peek(kind, target, options):
                        self.assertEqual((kind, target, options),
                                         (os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT))
                        waits.append(clock[0])
                        if len(waits) == 1:
                            if origin == 'wait':
                                interrupt()
                            return None
                        self.assertLess(clock[0], 105)
                        if origin == 'pause' and len(waits) == 2:
                            raise secondary
                        return SimpleNamespace(si_pid=pid, si_code=os.CLD_KILLED, si_status=signal.SIGKILL)
                    def wait(target, options):
                        self.assertEqual((target, options), (pid, os.WNOHANG))
                        self.assertLess(clock[0], 105)
                        self.assertFalse(reaped)
                        reaped.append(pid)
                        return pid, signal.SIGKILL, usage
                    def pause(delay):
                        pauses.append(delay)
                        if window == 'oversleep' and clock[0] == 104.996:
                            self.assertAlmostEqual(delay, 0.004)
                            clock[0] = 105.1
                            return
                        if len(pauses) == 1:
                            if origin == 'pause':
                                interrupt()
                            raise secondary
                        clock[0] += delay
                    def fail_setup():
                        raise self.api._Failure('deadline_exceeded')
                    stream = SimpleNamespace(fileno=fail_setup, close=lambda: None)
                    child = SimpleNamespace(pid=pid, stdout=stream, stderr=stream)
                    with patch.object(self.api, '_launch_native', return_value=child), \
                         patch.object(self.api, '_signal_group') as group_signal, \
                         patch.object(self.api, '_group_usage', side_effect=lambda _: (0, 0, [] if reaped else [pid])), \
                         patch.object(self.api.os, 'waitid', side_effect=peek), \
                         patch.object(self.api.os, 'wait4', side_effect=wait), \
                         patch.object(self.api.time, 'monotonic', side_effect=lambda: clock[0]), \
                         patch.object(self.api.time, 'sleep', side_effect=pause), self.assertRaises(KeyboardInterrupt) as caught:
                        self.run_mocked_native([sys.executable, '-c', 'pass'], cwd=work, deadline=105,
                            limits=self.small_limits(), stdout_path=work/'out', stderr_path=work/'err')
                    self.assertIs(caught.exception, primary)
                    group_signal.assert_called_once_with(pid, signal.SIGKILL)
                    receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                    failure = receipt['cleanup_failure']
                    self.assertEqual(failure['group_exit_verified'], window == 'available')
                    self.assertEqual(failure['unreaped_leader_pid'], None if window == 'available' else pid)
                    self.assertEqual(receipt['exit_code'], -signal.SIGKILL if window == 'available' else None)
                    expected_waits = {'expired': 1, 'available': 2 if origin == 'wait' else 3,
                                      'oversleep': 1 if origin == 'wait' else 2}
                    self.assertEqual(len(waits), expected_waits[window])
                    self.assertEqual(failure['errors'][0]['stage'], 'group_child_wait' if origin == 'wait' else 'group_wait')

    @_fixture_group_capable_pin()
    def exercise_untraced_clock(self, gate, outcome):
        importlib.import_module("queue")
        receipts = self.capture_command_receipts()
        pid, cutoff, now = 42001, 105, 100
        first, second = KeyboardInterrupt("first cancellation"), SystemExit("clock interrupted")
        refusal = self.api._Failure("deadline_exceeded")
        usage = SimpleNamespace(ru_maxrss=0, ru_utime=0, ru_stime=0)
        waits, scans, pauses, faults, closed = [], [], [], [], []
        phase, terminal, reaped = "setup", False, False
        work = self.work / (gate + "-" + outcome)
        work.mkdir()

        def clock():
            nonlocal phase, now
            if gate == "after_scan" and phase == "consumed":
                phase = "after_scan"
                return now  # Allow the cached post-wait census, then fault its confirmation.
            if gate == "final" and phase in ("consumed", "confirmed"):
                # Retire and confirm the cached, empty group before faulting the receipt clock.
                phase = "confirmed" if phase == "consumed" else "final"
                return now
            if phase == gate or (outcome == "unavailable" and faults):
                if not faults or outcome == "unavailable":
                    # Signal retries and the final wait each have a separate admission.
                    # A refused admission still checks retirement and the receipt clock.
                    limit = 6 if gate in ("signal_retry", "before_reap") else 4
                    self.assertLess(len(faults), limit, "unbounded clock retries")
                    fault = second if faults or gate in ("after_pause", "signal_retry") else first
                    faults.append(fault)
                    if outcome == "expired":
                        now = cutoff
                    raise fault
            return now

        def refuse():
            nonlocal phase
            phase = "entry"
            raise refusal

        def stop(group, signum):
            nonlocal phase
            self.assertEqual((group, signum), (pid, signal.SIGKILL))
            if gate == "signal_retry":
                phase = "signal_retry"
                raise first
            phase = "first_wait"

        def peek(kind, target, flags):
            nonlocal phase, terminal
            self.assertLess(now, cutoff)
            self.assertEqual((kind, target, flags), (os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT))
            waits.append(now)
            phase = "before_scan"
            if gate in ("after_pause", "after_normal_sleep", "before_sleep", "before_scan") and len(waits) == 1:
                return None
            terminal = True
            return SimpleNamespace(si_pid=pid, si_code=os.CLD_KILLED, si_status=signal.SIGKILL)

        def wait(target, flags):
            nonlocal phase, reaped
            self.assertEqual((target, flags), (pid, os.WNOHANG))
            self.assertTrue(terminal)
            self.assertFalse(reaped)
            phase, reaped = "consumed", True
            return pid, signal.SIGKILL, usage

        def members(group):
            nonlocal phase
            self.assertEqual(group, pid)
            self.assertFalse(reaped)
            scans.append(now)
            phase = "before_reap" if terminal else "before_sleep"
            return 0, 0, [pid]

        def pause(delay):
            nonlocal phase, now
            self.assertIn(gate, ("after_pause", "after_normal_sleep"))
            self.assertFalse(pauses)
            self.assertGreater(delay, 0)
            pauses.append(delay)
            now, phase = 100.00048828125, gate
            if gate == "after_normal_sleep":
                return
            raise first

        child = SimpleNamespace(pid=pid, stdout=SimpleNamespace(fileno=refuse, close=lambda: closed.append("out")),
                                stderr=SimpleNamespace(close=lambda: closed.append("err")))
        with patch.object(self.api, "_launch_native", return_value=child), \
             patch.object(self.api, "_signal_group", side_effect=stop) as kill, \
             patch.object(self.api.os, "waitid", side_effect=peek), \
             patch.object(self.api.os, "wait4", side_effect=wait), \
             patch.object(self.api, "_group_usage", side_effect=members), \
             patch.object(self.api, "time", SimpleNamespace(monotonic=clock, sleep=pause)), \
             self.assertRaises(KeyboardInterrupt) as caught:
            self.run_mocked_native([sys.executable, "-c", "pass"], cwd=work, deadline=cutoff,
                limits=self.small_limits(), stdout_path=work/"out", stderr_path=work/"err")
        self.assertIs(caught.exception, first)
        kill.assert_called_once_with(pid, signal.SIGKILL)
        self.assertEqual(closed, ["out", "err"])
        self.assertTrue(faults)
        receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
        failure = receipt["cleanup_failure"]
        self.assertEqual((receipt["status"], receipt["diagnostic"]), ("FAIL", refusal.code))
        self.assertEqual(receipt["wall_seconds"] is None, outcome == "unavailable")
        self.assertEqual(receipt["exit_code"], -signal.SIGKILL if reaped else None)
        self.assertEqual(failure["unreaped_leader_pid"], None if reaped else pid)
        if gate in ("before_reap", "after_scan"):
            self.assertEqual(reaped, gate == "after_scan")
        self.assertEqual([row["exception_type"] for row in failure["errors"] if row["stage"] == "cleanup_clock"],
                         [type(fault).__name__ for fault in faults])
        return waits, scans, pauses, failure

    def test_untraced_double_cancellation_respects_original_cutoff(self):
        for outcome in ("resume", "expired", "unavailable"):
            with self.subTest(outcome=outcome):
                waits, scans, pauses, failure = self.exercise_untraced_clock("after_pause", outcome)
                expected = [100, 100.00048828125] if outcome == "resume" else [100]
                self.assertEqual(waits, expected)
                self.assertEqual(scans, expected)
                self.assertEqual(len(pauses), 1)
                self.assertEqual(failure["group_exit_verified"], outcome == "resume")
                stages = [row["stage"] for row in failure["errors"]]
                self.assertEqual(stages[:2], ["group_wait", "cleanup_clock"])
                if outcome != "resume":
                    self.assertIn("leader_wait", stages)
                    self.assertGreaterEqual(stages.count("group_wait"), 2)

    def test_untraced_missing_timestamp_stops_at_each_cleanup_gate(self):
        for gate, expected_waits, expected_scans in (
            ("entry", 0, 0), ("signal_retry", 0, 0), ("first_wait", 0, 0),
            ("before_scan", 1, 0), ("before_reap", 1, 1), ("after_scan", 1, 1),
            ("before_sleep", 1, 1), ("final", 1, 1),
        ):
            with self.subTest(gate=gate):
                waits, scans, pauses, failure = self.exercise_untraced_clock(gate, "unavailable")
                self.assertEqual((len(waits), len(scans), len(pauses)), (expected_waits, expected_scans, 0))
                self.assertEqual(failure["group_exit_verified"], gate == "final")

    def test_untraced_clock_retry_at_cutoff_refuses_admission(self):
        for gate, expected_waits, expected_scans in (
            ("first_wait", 0, 0), ("after_normal_sleep", 1, 1),
            ("before_scan", 1, 0), ("before_reap", 1, 1), ("after_scan", 1, 1),
        ):
            with self.subTest(gate=gate):
                waits, scans, pauses, failure = self.exercise_untraced_clock(gate, "expired")
                self.assertEqual((len(waits), len(scans)), (expected_waits, expected_scans))
                self.assertEqual(len(pauses), int(gate == "after_normal_sleep"))
                self.assertFalse(failure["group_exit_verified"])

    def test_newly_observed_tracee_retries_interrupted_stop_before_reap(self):
        leader, worker, cutoff = 42001, 42002, 105
        for outcome in ("uninterrupted", "delivered", "twice_interrupted", "at_cutoff", "past_cutoff"):
            with self.subTest(outcome=outcome):
                trace = self.api._RuntimeTrace.__new__(self.api._RuntimeTrace)
                trace.leader, trace.leader_exit = leader, None
                trace.tids, trace.owned_tids, trace.created_tracees = {leader}, {leader}, 1
                first, second = KeyboardInterrupt("worker stop"), SystemExit("worker retry")
                now, observed, delivered = 100, False, False
                events = []

                def wait(target, flags, **_options):
                    nonlocal observed
                    self.assertEqual(flags, os.WNOHANG | trace._WALL)
                    events.append(("wait", target))
                    if not observed:
                        self.assertEqual(target, -leader)
                        observed = True
                        return worker, (signal.SIGSTOP << 8) | 0x7f, None
                    if not delivered:
                        return 0, 0, None
                    if worker in trace.tids and target in (-leader, worker):
                        return worker, signal.SIGKILL, None
                    if target == leader and worker in trace.tids:
                        return 0, 0, None
                    if trace.leader_exit is None:
                        return leader, 0, None
                    raise ChildProcessError()

                def stop(tid, sig):
                    nonlocal now, delivered
                    if tid == leader:
                        self.assertEqual(sig, signal.SIGKILL)
                        return
                    self.assertEqual((tid, sig), (worker, signal.SIGKILL))
                    self.assertIn(tid, trace.tids)
                    self.assertIn(tid, trace.owned_tids)
                    events.append(("signal", tid))
                    if outcome != "uninterrupted" and events.count(("signal", tid)) == 1:
                        now = {"at_cutoff": cutoff, "past_cutoff": cutoff + 1}.get(outcome, 101)
                        raise first
                    if outcome == "twice_interrupted":
                        raise second
                    delivered = True

                def pause(delay):
                    nonlocal now
                    self.assertFalse(delivered)
                    now = cutoff

                with patch.object(self.api, "time", SimpleNamespace(monotonic=lambda: now, sleep=pause)), \
                     patch.object(trace, "_wait_owned", side_effect=wait), patch.object(self.api.os, "kill", side_effect=stop):
                    if outcome == "uninterrupted":
                        trace.kill_and_reap(cutoff)
                    else:
                        with self.assertRaises(KeyboardInterrupt) as caught:
                            trace.kill_and_reap(cutoff)
                        self.assertIs(caught.exception, first)
                attempts = 2 if outcome in ("delivered", "twice_interrupted") else 1
                self.assertEqual(events[:1 + attempts], [("wait", -leader)] + [("signal", worker)] * attempts)
                self.assertEqual(events.count(("signal", worker)), attempts)
                if outcome in ("at_cutoff", "past_cutoff"):
                    self.assertEqual(len(events), 2)
                retired = outcome in ("uninterrupted", "delivered")
                self.assertEqual(trace.retirement_verified, retired)
                self.assertEqual(trace.tids, set() if retired else {leader, worker})
                self.assertEqual(trace.leader_exit, 0 if retired else None)

    @_fixture_group_capable_pin()
    def test_cleanup_error_sample_fits_command_receipt_and_counts_omissions(self):
        importlib.import_module("queue")
        leader, total = 42001, 1000
        usage = SimpleNamespace(ru_maxrss=0, ru_utime=0, ru_stime=0)
        padding = 0
        for label in ("base", "fits", "over"):
            work = self.work / label
            work.mkdir()
            pauses = 0
            first = KeyboardInterrupt("first cleanup pause")

            def refuse():
                raise self.api._Failure("deadline_exceeded")

            def peek(kind, target, flags):
                self.assertEqual((kind, target, flags), (os.P_PID, leader, os.WEXITED | os.WNOHANG | os.WNOWAIT))
                if pauses == total:
                    return SimpleNamespace(si_pid=leader, si_code=os.CLD_KILLED, si_status=signal.SIGKILL)
                return None

            def wait(target, flags):
                self.assertEqual((target, flags), (leader, os.WNOHANG))
                self.assertEqual(pauses, total)
                return leader, signal.SIGKILL, usage

            def pause(delay):
                nonlocal pauses
                pauses += 1
                self.assertLessEqual(pauses, total)
                raise first if pauses == 1 else SystemExit(pauses)

            stream = SimpleNamespace(fileno=refuse, close=lambda: None)
            proc = SimpleNamespace(pid=leader, stdout=stream, stderr=stream)
            argv = [sys.executable, "-c", "x" * (padding + int(label == "over"))]
            with patch.object(self.api, "_launch_native", return_value=proc), patch.object(self.api, "_signal_group"), \
                 patch.object(self.api.os, "waitid", side_effect=peek), \
                 patch.object(self.api.os, "wait4", side_effect=wait), \
                 patch.object(self.api, "_group_usage", return_value=(0, 0, [leader])), \
                 patch.object(self.api, "time", SimpleNamespace(monotonic=lambda: 100 + pauses / total, sleep=pause)), \
                 self.assertRaises(KeyboardInterrupt) as caught:
                self.run_mocked_native(argv, cwd=work, deadline=105, limits=self.small_limits(),
                                     stdout_path=work/"out", stderr_path=work/"err")
            self.assertIs(caught.exception, first)
            self.assertEqual(pauses, total)
            raw = (work/"out.receipt.json").read_bytes()
            self.assertLessEqual(len(raw), 65536)
            receipt = json.loads(raw)
            self.assertEqual(receipt["argv"], argv)
            self.assertEqual((receipt["status"], receipt["diagnostic"], receipt["exit_code"]),
                             ("FAIL", "deadline_exceeded", -signal.SIGKILL))
            failure = receipt["cleanup_failure"]
            self.assertTrue(failure["group_exit_verified"])
            self.assertEqual(failure["remaining_group_member_ids"], [])
            self.assertIsNone(failure["unreaped_leader_pid"])
            rows = failure["errors"]
            self.assertGreater(failure["omitted_errors"], 0)
            self.assertEqual(len(rows) + failure["omitted_errors"], total)
            self.assertEqual([row["stage"] for row in rows], ["group_wait"] * len(rows))
            self.assertEqual([row["exception_type"] for row in rows], ["KeyboardInterrupt"] + ["SystemExit"] * (len(rows) - 1))
            if label == "base":
                self.assertGreaterEqual(len(rows), 2)
                self.assertLessEqual(len(rows), 16)
                # Size the next argv so that two diagnostic rows fit exactly,
                # including the newline written by the real private JSON writer.
                failure["errors"] = rows[:2]
                failure["omitted_errors"] = total - 2
                padding = 65536 - len(canonical(receipt)) - 1
            else:
                self.assertEqual(len(rows), 2 if label == "fits" else 1)
                if label == "fits":
                    self.assertEqual(len(raw), 65536)

    def test_returned_trace_stops_check_cutoff_before_each_operation(self):
        leader, child, end = 42001, 42002, 105
        # Ordinary dispatch may observe a new child just as the command expires.
        # Keep both owned stops for retirement without resuming ordinary work.
        for boundary in ("before dispatch", "before resume", "on time"):
            with self.subTest(ordinary_trace=boundary):
                trace = object.__new__(self.api._RuntimeTrace)
                trace.deadline, trace.ctypes, trace.initial = end, ctypes, True
                trace.leader, trace.tids, trace.owned_tids = leader, {leader}, {leader}
                trace.new_tids, trace.created_tracees = set(), 1
                clock = [end if boundary == "before dispatch" else end - 1]
                calls = []
                stop = ((1 << 16) | (signal.SIGTRAP << 8) | 0x7f)
                waits = [(leader, stop, None)]

                def observe(tid, flags):
                    calls.append(("wait", tid))
                    return waits.pop() if waits else (0, 0, None)

                def ptrace(request, tid, addr, data):
                    if request == 0x4201:
                        data._obj.value = child
                        if boundary == "before resume":
                            clock[0] = end
                    calls.append((request, tid))

                trace._wait_owned, trace._ptrace = observe, ptrace
                with patch.object(self.api.time, "monotonic", side_effect=lambda: clock[0]):
                    if boundary == "on time":
                        self.assertEqual(trace.drain(), 1)
                    else:
                        self.failure("deadline_exceeded", trace.drain)
                if boundary == "before dispatch":
                    self.assertEqual(calls, [])
                    self.assertEqual(trace.owned_tids, {leader})
                else:
                    self.assertEqual(trace.owned_tids, {leader, child})
                    self.assertEqual(trace.tids, {leader, child})
                    self.assertEqual((24, leader) in calls, boundary == "on time")
        usage = object()
        for boundary in ("timely", "group_wait", "tid_wait", "ptrace", "child_signal", "simple_stop", "terminal"):
            with self.subTest(boundary=boundary):
                now, consumed = 100, False
                operations = []
                trace = self.api._RuntimeTrace.__new__(self.api._RuntimeTrace)
                trace.ctypes, trace.leader, trace.leader_exit, trace.leader_usage = ctypes, leader, None, None
                trace.tids, trace.owned_tids, trace.new_tids, trace.created_tracees = {leader}, {leader}, set(), 1

                def wait(target, flags, **_options):
                    nonlocal now, consumed
                    self.assertEqual(flags, os.WNOHANG | trace._WALL)
                    if not consumed:
                        if boundary == "tid_wait" and target == -leader:
                            return 0, 0, None
                        self.assertEqual(target, leader if boundary == "tid_wait" else -leader)
                        consumed = True
                        if boundary in ("group_wait", "tid_wait", "simple_stop", "terminal"):
                            now = end
                        stop = (signal.SIGTRAP << 8) | 0x7f
                        if boundary == "terminal":
                            return leader, signal.SIGKILL, usage
                        return leader, stop if boundary == "simple_stop" else (3 << 16) | stop, None
                    if target > 0:
                        return target, signal.SIGKILL, usage
                    raise ChildProcessError()

                def ptrace(request, tid, address, data):
                    nonlocal now
                    self.assertEqual((request, tid), (0x4201, leader))
                    operations.append("ptrace")
                    ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong)).contents.value = child
                    if boundary == "ptrace":
                        now = end + 1

                def stop(tid, sig):
                    nonlocal now
                    self.assertEqual(sig, signal.SIGKILL)
                    if consumed:
                        operations.append(tid)
                        if boundary == "child_signal" and tid == child:
                            now = end

                with patch.object(self.api.time, "monotonic", side_effect=lambda: now), \
                     patch.object(trace, "_wait_owned", side_effect=wait), patch.object(self.api.os, "kill", side_effect=stop), \
                     patch.object(trace, "_ptrace", side_effect=ptrace):
                    if boundary == "timely":
                        trace.kill_and_reap(end)
                    else:
                        with self.assertRaises(self.api._Failure):
                            trace.kill_and_reap(end)
                expected = {"timely": ["ptrace", child, leader], "ptrace": ["ptrace"], "child_signal": ["ptrace", child]}
                self.assertTrue(consumed)
                self.assertEqual(operations, expected.get(boundary, []))
                self.assertEqual(trace.retirement_verified, boundary == "timely")
                self.assertEqual(child in trace.owned_tids, boundary in expected)
                if boundary in ("terminal", "timely"):
                    self.assertEqual(trace.leader_exit, -signal.SIGKILL)
                    self.assertIs(trace.leader_usage, usage)
                else:
                    self.assertIn(leader, trace.tids)

    def test_consumed_clone_stop_finishes_after_event_message_interrupt(self):
        leader, reporter, child, cutoff = 42001, 42002, 42003, 105
        for case in ('uninterrupted', 'retry succeeds', 'twice interrupted', 'invalidated', 'cutoff'):
            with self.subTest(case=case):
                trace = self.api._RuntimeTrace.__new__(self.api._RuntimeTrace)
                trace.ctypes, trace.leader, trace.leader_exit = ctypes, leader, None
                trace.tids, trace.owned_tids, trace.new_tids, trace.created_tracees = {leader}, {leader}, set(), 1
                now, reported = 100, False
                reads, signals, live = [], [], {reporter, child}
                primary, secondary = KeyboardInterrupt('event read'), SystemExit('event retry')

                def wait(target, flags, **_options):
                    nonlocal now, reported
                    self.assertEqual(flags, os.WNOHANG | trace._WALL)
                    if not reported:
                        self.assertEqual(target, -leader)
                        reported = True
                        return reporter, (3 << 16) | (signal.SIGTRAP << 8) | 0x7f, None
                    if reporter not in signals:
                        # The consumed clone stop is never delivered a second time.
                        now = cutoff
                        return 0, 0, None
                    if target == -leader and child not in trace.owned_tids:
                        return child, (signal.SIGSTOP << 8) | 0x7f, None
                    for tid in signals:
                        if tid in live and target in (tid, -leader):
                            live.remove(tid)
                            return tid, signal.SIGKILL, None
                    if target == leader and live:
                        return 0, 0, None
                    if not live and trace.leader_exit is None:
                        return leader, 0, None
                    raise ChildProcessError()

                def ptrace(request, tid, address, data):
                    nonlocal now
                    self.assertEqual((request, tid), (0x4201, reporter))
                    self.assertLess(now, cutoff)
                    reads.append(tid)
                    if case != 'uninterrupted' and len(reads) == 1:
                        if case == 'cutoff':
                            now = cutoff
                        raise primary
                    if case == 'twice interrupted':
                        raise secondary
                    if case == 'invalidated':
                        raise self.api._Failure('executor_unavailable')
                    ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong)).contents.value = child

                def stop(tid, sig):
                    self.assertLess(now, cutoff)
                    self.assertEqual(sig, signal.SIGKILL)
                    self.assertIn(tid, trace.owned_tids)
                    if tid != leader:
                        signals.append(tid)

                with patch.object(self.api.time, 'monotonic', side_effect=lambda: now), \
                     patch.object(trace, '_wait_owned', side_effect=wait), patch.object(self.api.os, 'kill', side_effect=stop), \
                     patch.object(trace, '_ptrace', side_effect=ptrace):
                    if case == 'uninterrupted':
                        trace.kill_and_reap(cutoff)
                    else:
                        with self.assertRaises(KeyboardInterrupt) as caught:
                            trace.kill_and_reap(cutoff)
                        self.assertIs(caught.exception, primary)
                expected = ([child, reporter] if case in ('uninterrupted', 'retry succeeds') else
                            [] if case == 'cutoff' else [reporter, child])
                self.assertEqual(signals, expected)
                self.assertEqual(len(reads), 1 if case in ('uninterrupted', 'cutoff') else 2)
                self.assertEqual(trace.retirement_verified, case != 'cutoff')
                self.assertEqual(trace.tids, {leader, reporter} if case == 'cutoff' else set())
                self.assertEqual(trace.leader_exit, None if case == 'cutoff' else 0)

    def test_interrupted_clock_resumes_consumed_trace_stop(self):
        leader, child, end = 42001, 42002, 105
        for gate, retry in (("ptrace", "timely"), ("child", "timely"), ("leader", "timely"),
                            ("child", "expired"), ("leader", "unavailable")):
            with self.subTest(gate=gate, retry=retry):
                trace = self.api._RuntimeTrace.__new__(self.api._RuntimeTrace)
                trace.ctypes, trace.leader, trace.leader_exit = ctypes, leader, None
                trace.tids, trace.owned_tids, trace.new_tids, trace.created_tracees = {leader}, {leader}, set(), 1
                phase, now = "entry", 100
                first, second = KeyboardInterrupt("stop clock"), SystemExit("retry clock")
                faults, operations = [], []

                def clock():
                    nonlocal now
                    if phase == gate and (not faults or retry == "unavailable"):
                        error = first if not faults else second
                        faults.append(error)
                        self.assertLessEqual(len(faults), 2)
                        if retry == "expired":
                            now = end
                        raise error
                    return now

                def wait(target, flags, **_options):
                    nonlocal phase
                    if phase == "entry":
                        self.assertEqual(target, -leader)
                        phase = "ptrace"
                        return leader, (3 << 16) | (signal.SIGTRAP << 8) | 0x7f, None
                    self.assertEqual(phase, "sent", "another wait abandoned the consumed stop")
                    if target > 0:
                        return target, signal.SIGKILL, None
                    raise ChildProcessError()

                def ptrace(request, tid, address, data):
                    nonlocal phase
                    operations.append("ptrace")
                    ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong)).contents.value = child
                    phase = "child"

                def stop(tid, sig):
                    nonlocal phase
                    if phase != "entry":
                        operations.append(tid)
                        phase = "leader" if tid == child else "sent"

                with patch.object(self.api.time, "monotonic", side_effect=clock), \
                     patch.object(trace, "_wait_owned", side_effect=wait), patch.object(self.api.os, "kill", side_effect=stop), \
                     patch.object(trace, "_ptrace", side_effect=ptrace), self.assertRaises(KeyboardInterrupt) as caught:
                    trace.kill_and_reap(end)
                self.assertIs(caught.exception, first)
                self.assertEqual(faults, [first, second] if retry == "unavailable" else [first])
                expected = {"timely": ["ptrace", child, leader], "expired": ["ptrace"], "unavailable": ["ptrace", child]}
                self.assertEqual(operations, expected[retry])
                self.assertEqual(trace.retirement_verified, retry == "timely")

    def test_interrupted_tracee_signal_retries_before_first_retirement_wait(self):
        importlib.import_module("queue")
        receipts = self.capture_command_receipts()
        class Guard:
            executable_fd, loader_fd = 71, 72

        leader, worker, end = 42001, 42002, 105
        usage = SimpleNamespace(ru_maxrss=0, ru_utime=0, ru_stime=0)
        for outcome in ("delivered", "expired", "twice_interrupted"):
            with self.subTest(outcome=outcome):
                work = self.work / outcome
                work.mkdir()
                trace = self.api._RuntimeTrace.__new__(self.api._RuntimeTrace)
                trace.tids, trace.owned_tids = set(), set()
                trace.leader_exit, trace.leader_usage, trace.deadline = None, None, end
                now, consumed = 100, False
                tid_error = SystemExit("TID stop")
                signals, waits = [], []
                delivered = set()

                def wait(target, flags, **_options):
                    nonlocal consumed
                    self.assertEqual(flags, os.WNOHANG | trace._WALL)
                    if not consumed:
                        self.assertEqual(target, leader)
                        consumed = True
                        return leader, (signal.SIGTRAP << 8) | 0x7f, None
                    waits.append(target)
                    if target == -leader and leader in delivered and trace.leader_exit is None:
                        return leader, signal.SIGKILL, usage
                    if target == worker and worker in delivered:
                        return worker, signal.SIGKILL, usage
                    if not trace.tids:
                        raise ChildProcessError()
                    return 0, 0, None

                def refuse(tid, status, child_usage):
                    trace.tids.add(worker)
                    trace.owned_tids.add(worker)
                    raise self.api._Failure("executor_identity_mismatch")

                def stop(tid, sig):
                    nonlocal now
                    self.assertTrue(consumed)
                    self.assertEqual(sig, signal.SIGKILL)
                    self.assertFalse(waits)
                    signals.append(tid)
                    if tid == leader and (signals.count(leader) == 1 or outcome == "twice_interrupted"):
                        if outcome == "expired":
                            now = end
                        raise tid_error
                    delivered.add(tid)

                def pause(delay):
                    nonlocal now
                    self.assertNotIn(leader, delivered)
                    now = end

                stream = SimpleNamespace(fileno=lambda: 7, close=lambda: None)
                proc = SimpleNamespace(pid=leader, stdout=stream, stderr=stream)
                with patch.object(self.api, "_RuntimeGuard", Guard), patch.object(self.api, "_RuntimeTrace", return_value=trace), \
                     patch.object(os, "pidfd_open", side_effect=ProcessLookupError), \
                     patch.object(trace, "_status", side_effect=refuse), patch.object(trace, "receipt", return_value={}), \
                     patch.object(trace, "close"), patch.object(self.api.fcntl, "fcntl", return_value=255), \
                     patch.object(self.api, "_launch_native", return_value=proc), patch.object(self.api.os, "set_blocking"), \
                     patch.object(self.api.selectors, "DefaultSelector"), patch.object(trace, "_wait_owned", side_effect=wait), \
                     patch.object(self.api, "_signal_group") as group, \
                     patch.object(self.api.os, "kill", side_effect=stop), \
                     patch.object(self.api, "time", SimpleNamespace(monotonic=lambda: now, sleep=pause)), \
                     self.assertRaises(SystemExit) as caught:
                    self.run_mocked_native(["/proc/self/fd/71"], cwd=work, deadline=end, limits=self.small_limits(),
                        stdout_path=work/"out", stderr_path=work/"err", runtime_guard=Guard())
                self.assertIs(caught.exception, tid_error)
                group.assert_not_called()
                self.assertEqual(signals.count(leader), 1 if outcome == "expired" else 2)
                self.assertLessEqual(signals.count(worker), 1)
                if outcome != "expired":
                    self.assertEqual(signals.count(worker), 1)
                self.assertEqual(bool(waits), outcome != "expired")
                receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                self.assertEqual(receipt["exit_code"], -signal.SIGKILL if outcome == "delivered" else None)
                self.assertEqual(receipt["cleanup_failure"]["reaping_verified"], outcome == "delivered")

    def test_traced_signal_and_first_wait_require_remaining_time(self):
        importlib.import_module("queue")
        receipts = self.capture_command_receipts()
        class Guard:
            executable_fd, loader_fd = 71, 72

        leader, worker, cutoff = 42001, 42002, 105
        usage = SimpleNamespace(ru_maxrss=0, ru_utime=0, ru_stime=0)
        for transition, observed in (("group", 104), ("group", 105), ("group", 106),
                                     ("first_tid", 105), ("last_tid", 106), ("cancel", 104)):
            with self.subTest(transition=transition, observed=observed):
                work = self.work / f"{transition}-{observed}"
                work.mkdir()
                now, faults = 100, []
                signals, waits = [], []
                initial = self.api._Failure("deadline_exceeded")
                first, second = KeyboardInterrupt("TID signal"), SystemExit("clock")
                trace = self.api._RuntimeTrace.__new__(self.api._RuntimeTrace)
                trace.leader_exit, trace.leader_usage = None, None
                trace.tids, trace.owned_tids = {worker}, {worker}

                def refuse():
                    raise initial

                def stop_group(group, sig):
                    nonlocal now
                    self.assertEqual((group, sig), (leader, signal.SIGKILL))
                    now = observed if transition == "group" else 104

                def stop_tid(tid, sig):
                    nonlocal now
                    self.assertEqual(sig, signal.SIGKILL)
                    signals.append(tid)
                    if transition == "cancel":
                        raise first
                    if (transition == "first_tid" and len(signals) == 1
                            or transition == "last_tid" and len(signals) == 2):
                        now = observed

                def clock():
                    if transition == "cancel" and signals and len(faults) < 2:
                        faults.append(second)
                        raise second
                    return now

                def wait(target, flags, **_options):
                    self.assertEqual(flags, os.WNOHANG | trace._WALL)
                    waits.append(target)
                    if target == -leader and trace.leader_exit is None:
                        return leader, signal.SIGKILL, usage
                    if target == worker:
                        return worker, signal.SIGKILL, usage
                    raise ChildProcessError()

                stream = SimpleNamespace(fileno=refuse, close=lambda: None)
                child = SimpleNamespace(pid=leader, stdout=stream, stderr=stream)
                with patch.object(self.api, "_RuntimeGuard", Guard), patch.object(self.api, "_RuntimeTrace", return_value=trace), \
                     patch.object(os, "pidfd_open", side_effect=ProcessLookupError), \
                     patch.object(trace, "receipt", return_value={}), patch.object(trace, "close"), \
                     patch.object(self.api.fcntl, "fcntl", return_value=255), \
                     patch.object(self.api, "_launch_native", return_value=child), \
                     patch.object(self.api, "_signal_group", side_effect=stop_group) as stop, \
                     patch.object(self.api.os, "kill", side_effect=stop_tid), patch.object(trace, "_wait_owned", side_effect=wait), \
                     patch.object(self.api, "time", SimpleNamespace(monotonic=clock, sleep=self.fail)), \
                     self.assertRaises(KeyboardInterrupt if transition == "cancel" else self.api._Failure) as caught:
                    self.run_mocked_native(["/proc/self/fd/71"], cwd=work, deadline=cutoff, limits=self.small_limits(),
                        stdout_path=work/"out", stderr_path=work/"err", runtime_guard=Guard())
                self.assertIs(caught.exception, first if transition == "cancel" else initial)
                stop.assert_called_once_with(leader, signal.SIGKILL)
                retired = transition == "group" and observed < cutoff
                expected_signals = {"group": 2 if retired else 0, "first_tid": 1, "last_tid": 2, "cancel": 1}
                self.assertEqual(len(signals), expected_signals[transition])
                self.assertEqual(len(set(signals)), len(signals))
                self.assertEqual(waits, [-leader, worker, -leader] if retired else [])
                self.assertEqual(len(faults), 2 if transition == "cancel" else 0)
                receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                self.assertEqual(receipt["exit_code"], -signal.SIGKILL if retired else None)
                if retired:
                    self.assertNotIn("cleanup_failure", receipt)
                else:
                    failure = receipt["cleanup_failure"]
                    self.assertFalse(failure["reaping_verified"])
                    self.assertEqual(failure["remaining_tracee_ids"], [leader, worker])

    @_fixture_group_capable_pin()
    def test_untraced_first_wait_refuses_strictly_late_unreaped_leader(self):
        importlib.import_module("queue")
        receipts = self.capture_command_receipts()
        leader, cutoff = 42001, 105
        usage = SimpleNamespace(ru_maxrss=0, ru_utime=0, ru_stime=0)
        for after_signal in (104, 105, 106):
            with self.subTest(after_signal=after_signal):
                work = self.work / str(after_signal)
                work.mkdir()
                now = 100
                first = KeyboardInterrupt("command")

                def refuse():
                    raise first

                def stop_group(group, sig):
                    nonlocal now
                    self.assertEqual((group, sig), (leader, signal.SIGKILL))
                    now = after_signal

                stream = SimpleNamespace(fileno=refuse, close=lambda: None)
                child = SimpleNamespace(pid=leader, stdout=stream, stderr=stream)
                terminal = SimpleNamespace(si_pid=leader, si_code=os.CLD_KILLED, si_status=signal.SIGKILL)
                with patch.object(self.api, "_launch_native", return_value=child), \
                     patch.object(self.api, "_signal_group", side_effect=stop_group) as stop, \
                     patch.object(self.api.os, "waitid", return_value=terminal) as peek, \
                     patch.object(self.api.os, "wait4", return_value=(leader, signal.SIGKILL, usage)) as wait, \
                     patch.object(self.api, "_group_usage", return_value=(0, 0, [leader])) as scan, \
                     patch.object(self.api, "time", SimpleNamespace(monotonic=lambda: now, sleep=self.fail)), \
                     self.assertRaises(KeyboardInterrupt) as caught:
                    self.run_mocked_native([sys.executable, "-c", "pass"], cwd=work, deadline=cutoff,
                        limits=self.small_limits(), stdout_path=work/"out", stderr_path=work/"err")
                self.assertIs(caught.exception, first)
                stop.assert_called_once_with(leader, signal.SIGKILL)
                receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                self.assertEqual(receipt["status"], "FAIL")
                if after_signal <= cutoff:
                    peek.assert_called_once_with(os.P_PID, leader, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                    wait.assert_called_once_with(leader, os.WNOHANG)
                    scan.assert_called_once_with(leader)
                    self.assertEqual(receipt["exit_code"], -signal.SIGKILL)
                    self.assertNotIn("cleanup_failure", receipt)
                else:
                    peek.assert_not_called()
                    wait.assert_not_called()
                    scan.assert_not_called()
                    self.assertIsNone(receipt["exit_code"])
                    failure = receipt["cleanup_failure"]
                    self.assertEqual(failure["unreaped_leader_pid"], leader)
                    self.assertFalse(failure["group_exit_verified"])
                    self.assertIsNone(failure["remaining_group_member_ids"])

    def test_traced_retirement_retries_first_clock_for_reaped_leader(self):
        leader, adopted, cutoff = 42001, 42002, 105
        for window in ("available", "expired_empty", "expired_child", "unavailable"):
            with self.subTest(window=window):
                trace = self.api._RuntimeTrace.__new__(self.api._RuntimeTrace)
                trace.leader, trace.leader_exit, trace.tids = leader, 0, set()
                trace.owned_tids, trace.created_tracees = {leader}, 0
                first, second = KeyboardInterrupt("entry clock"), SystemExit("retry clock")
                now = cutoff - 1 if window == "available" else cutoff + 1
                clock_events = iter([first, second] if window == "unavailable" else [first, now])
                clock_reads = 0

                def clock():
                    nonlocal clock_reads
                    clock_reads += 1
                    self.assertLessEqual(clock_reads, 16, "Retirement must finish within the constructed schedule")
                    event = next(clock_events, now)
                    if isinstance(event, BaseException):
                        raise event
                    return event

                with patch.object(self.api.time, "monotonic", side_effect=clock) as read, \
                     patch.object(self.api.os, "wait4",
                                  side_effect=[(adopted, signal.SIGKILL, None), ChildProcessError()]) as wait, \
                     patch.object(self.api.os, "waitid") as peek, \
                     self.assertRaises(KeyboardInterrupt) as caught:
                    trace.kill_and_reap(cutoff)
                self.assertIs(caught.exception, first)
                wait.assert_not_called()
                peek.assert_not_called()
                self.assertEqual(trace.retirement_verified, window != "unavailable")
                self.assertNotIn(adopted, trace.owned_tids)
                if window == "unavailable":
                    self.assertEqual(read.call_count, 2)

        worker, pidfd = adopted, 73
        for gap in ("before consume", "after consume", "before bookkeeping", "still running"):
            with self.subTest(worker_wait=gap), ExitStack() as mocks:
                trace = self.api._RuntimeTrace.__new__(self.api._RuntimeTrace)
                trace.leader, trace.leader_exit = leader, None
                trace.deadline = cutoff
                trace.tids, trace.owned_tids = {leader, worker}, {leader, worker}
                trace.pending, trace.created_tracees = {}, 2
                states = {leader: "running", worker: "running" if gap == "still running" else "terminal"}
                cancelled = KeyboardInterrupt(gap)
                signaled, recovered = [], []
                retiring = False

                def kill(tid, sig):
                    self.assertEqual(sig, signal.SIGKILL)
                    self.assertNotEqual(states[tid], "collected", "A collected TID is no longer signalable")
                    signaled.append(tid)
                    states[tid] = "terminal"

                def waitid(kind, ident, flags):
                    if kind == os.P_PGID:
                        self.assertEqual(ident, leader)
                        tid = worker if states[worker] == "terminal" else leader
                    elif kind == os.P_PIDFD:
                        self.assertEqual(ident, pidfd)
                        tid = worker
                    else:
                        self.assertEqual(kind, os.P_PID)
                        tid = ident
                    if states[tid] != "terminal":
                        return None
                    if not flags & os.WNOWAIT:
                        self.assertEqual(kind, os.P_PIDFD)
                        recovered.append(tid)
                        states[tid] = "collected"
                    return SimpleNamespace(si_pid=tid, si_code=os.CLD_KILLED, si_status=signal.SIGKILL)

                def wait4(tid, flags):
                    if states[tid] == "running":
                        return 0, 0, None
                    self.assertEqual(states[tid], "terminal")
                    if tid == worker and not retiring and gap == "before consume":
                        raise cancelled
                    states[tid] = "collected"
                    if tid == worker and not retiring and gap == "after consume":
                        raise cancelled
                    return tid, signal.SIGKILL, None

                def clock():
                    nonlocal clock_reads
                    clock_reads += 1
                    self.assertLess(clock_reads, 80)
                    return 100 + clock_reads / 100

                clock_reads = 0
                mocks.enter_context(patch.object(self.api.time, "monotonic", side_effect=clock))
                mocks.enter_context(patch.object(self.api.os, "waitid", side_effect=waitid))
                mocks.enter_context(patch.object(self.api.os, "wait4", side_effect=wait4))
                mocks.enter_context(patch.object(self.api.os, "kill", side_effect=kill))
                mocks.enter_context(patch.object(self.api, "_signal_group", side_effect=kill))
                mocks.enter_context(patch.object(self.api, "_group_usage", side_effect=lambda pgid: (
                    0, 0, [tid for tid, state in states.items() if state != "collected"])))
                mocks.enter_context(patch.object(Path, "read_text", return_value=f"Tgid:\t{worker}\n"))
                mocks.enter_context(patch.object(self.api.os, "pidfd_open", return_value=pidfd))
                mocks.enter_context(patch.object(self.api.os, "getpgid", return_value=leader))
                close_fd = mocks.enter_context(patch.object(self.api.os, "close"))
                if gap == "still running":
                    self.assertEqual(trace.drain(), 0)
                else:
                    with patch.object(trace, "_status", side_effect=cancelled), \
                         self.assertRaises(KeyboardInterrupt) as caught:
                        trace.drain()
                    self.assertIs(caught.exception, cancelled)
                retiring = True
                trace.kill_and_reap(cutoff)
                self.assertTrue(trace.retirement_verified)
                self.assertEqual(trace.leader_exit, -signal.SIGKILL)
                self.assertEqual(states, {leader: "collected", worker: "collected"})
                self.assertFalse(trace.tids)
                self.assertEqual(worker in signaled, gap == "still running")
                self.assertEqual(recovered, [worker] if gap == "before consume" else [])
                if recovered:
                    close_fd.assert_called_once_with(pidfd)

        for gap in ("handler before consume", "handler after consume", "before bookkeeping", "partial bookkeeping",
                    "interrupted before consume", "interrupted after consume", "retirement expired",
                    "interrupted during retirement", "recovered after cutoff"):
            with self.subTest(leader_wait=gap), ExitStack() as mocks:
                trace = self.api._RuntimeTrace.__new__(self.api._RuntimeTrace)
                trace.leader, trace.leader_exit = leader, None
                trace.tids, trace.owned_tids, trace.pending = {leader}, {leader}, {}
                trace.leader_pin = pidfd
                state = "original zombie"
                primary = KeyboardInterrupt(gap)
                usage = SimpleNamespace(ru_maxrss=29, ru_utime=1.25, ru_stime=0.5)
                flags = os.WNOHANG | trace._WALL

                def interrupt(*_):
                    raise primary

                def consume(target, options):
                    nonlocal state
                    self.assertEqual((target, options, state), (leader, flags, "original zombie"))
                    if gap in ("interrupted before consume", "retirement expired", "interrupted during retirement",
                               "recovered after cutoff"):
                        raise primary
                    if gap == "handler before consume":
                        signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
                    state = "released"
                    if gap == "handler after consume":
                        signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
                    if gap == "interrupted after consume":
                        raise primary
                    return leader, signal.SIGKILL, usage

                def pinned_wait(number, kind, fd, info, options, times):
                    nonlocal state, now
                    self.assertEqual((number, kind, fd, options), (247, os.P_PIDFD, pidfd, flags | os.WEXITED))
                    if state == "released":
                        ctypes.set_errno(errno.ECHILD)
                        return -1  # The pidfd can never name a different child.
                    self.assertEqual(state, "original zombie")
                    struct.pack_into("=iii4xiii", info._obj, 0, signal.SIGCHLD, 0,
                                     os.CLD_KILLED, leader, 0, signal.SIGKILL)
                    times._obj[:5] = (1, 250000, 0, 500000, 29)
                    state = "released"
                    if gap == "recovered after cutoff":
                        now = cutoff + 1
                    return 0

                libc = mocks.enter_context(patch.object(ctypes, "CDLL"))
                pinned = libc.return_value.syscall
                pinned.side_effect = pinned_wait
                previous = signal.signal(signal.SIGINT, interrupt)
                mocks.callback(signal.signal, signal.SIGINT, previous)
                mocked_wait = mocks.enter_context(patch.object(os, "wait4", side_effect=consume))
                peek = mocks.enter_context(patch.object(os, "waitid", return_value=SimpleNamespace(
                    si_pid=leader, si_code=os.CLD_KILLED, si_status=signal.SIGKILL)))
                census = mocks.enter_context(patch.object(self.api, "_group_usage", return_value=(0, 0, [leader])))
                fence = mocks.enter_context(patch.object(self.api, "_signal_group"))

                def kill_tracee(pid, sig):
                    self.assertEqual((gap, state, pid, sig),
                                     ("interrupted during retirement", "original zombie", leader, signal.SIGKILL))

                mocks.enter_context(patch.object(os, "kill", side_effect=kill_tracee))
                if gap != "interrupted during retirement":
                    with self.assertRaises(KeyboardInterrupt) as caught:
                        trace._wait_owned(leader, flags)
                        self.assertIn(gap, ("before bookkeeping", "partial bookkeeping"))
                        if gap == "partial bookkeeping":
                            trace.tids.discard(leader)
                            trace.leader_exit, trace.leader_usage = -signal.SIGKILL, None
                        raise primary
                    self.assertIs(caught.exception, primary)
                    self.assertIs(signal.getsignal(signal.SIGINT), interrupt)
                now = cutoff + 1 if gap == "retirement expired" else cutoff - 1
                mocks.enter_context(patch.object(self.api.time, "monotonic", side_effect=lambda: now))
                mocks.enter_context(patch.object(self.api.time, "sleep", side_effect=self.fail))
                if gap in ("interrupted after consume", "retirement expired", "recovered after cutoff"):
                    with self.assertRaises(ChildProcessError if gap == "interrupted after consume" else self.api._Failure):
                        trace.kill_and_reap(cutoff)
                    self.assertFalse(trace.retirement_verified)
                    if gap == "recovered after cutoff":
                        self.assertEqual(trace.leader_exit, -signal.SIGKILL)
                        self.assertEqual(trace.leader_usage.ru_maxrss, 29)
                    else:
                        self.assertIsNone(trace.leader_exit)
                else:
                    if gap == "interrupted during retirement":
                        with self.assertRaises(KeyboardInterrupt) as caught:
                            trace.kill_and_reap(cutoff)
                        self.assertIs(caught.exception, primary)
                    else:
                        trace.kill_and_reap(cutoff)
                    self.assertTrue(trace.retirement_verified)
                    self.assertEqual(trace.leader_exit, -signal.SIGKILL)
                    self.assertFalse(trace.tids)
                    observed = trace.leader_usage
                    self.assertEqual((observed.ru_maxrss, observed.ru_utime, observed.ru_stime), (29, 1.25, 0.5))
                self.assertEqual(pinned.call_count, int(gap in ("interrupted before consume",
                                                                "interrupted after consume",
                                                                "interrupted during retirement",
                                                                "recovered after cutoff")))
                self.assertEqual(state, "original zombie" if gap == "retirement expired" else "released")
                mocked_wait.assert_called_once_with(leader, flags)
                self.assertEqual(peek.call_count, 2 if gap == "interrupted during retirement" else 1)
                fence.assert_called_once_with(leader, signal.SIGKILL)
                self.assertEqual(census.call_count, 2)

    def test_traced_empty_group_receipt_preserves_expired_entry_proof(self):
        importlib.import_module("queue")
        receipts = self.capture_command_receipts()
        class Guard:
            executable_fd, loader_fd = 71, 72

        leader, cutoff = 42001, 105
        for window in ('expired entry', 'timely completion', 'late completion', 'interrupted late completion',
                       'interrupted timely completion', 'interrupted cutoff completion', 'timestamp unavailable'):
            with self.subTest(window=window), ExitStack() as mocks:
                work = self.work / window
                work.mkdir()
                trace = self.api._RuntimeTrace.__new__(self.api._RuntimeTrace)
                trace.tids, trace.owned_tids = set(), set()
                usage = SimpleNamespace(ru_maxrss=0, ru_utime=0, ru_stime=0)
                primary = KeyboardInterrupt('command cancelled')
                now, pending = 100, 0

                def drain():
                    trace._cleanup_status(leader, 0, usage, self.fail, self.fail)
                    raise primary

                retire = trace.kill_and_reap

                def retire_at_window(deadline):
                    nonlocal now
                    self.assertEqual(deadline, cutoff)
                    now = cutoff if window == 'expired entry' else cutoff - 1
                    return retire(deadline)

                def wait(target, flags, **_options):
                    nonlocal now, pending
                    self.assertEqual((target, flags), (-leader, os.WNOHANG | trace._WALL))
                    if group_wait.call_count > 1:
                        # A fresh wait cannot substitute for the earlier timely observation.
                        now = cutoff + 1
                    else:
                        if window in ('late completion', 'interrupted late completion', 'expired entry'):
                            now = cutoff + 1
                        elif window == 'interrupted cutoff completion':
                            now = cutoff
                        if window == 'timestamp unavailable':
                            pending = 2
                        elif window.startswith('interrupted') or window == 'expired entry':
                            pending = 1
                    raise ChildProcessError()

                def clock():
                    nonlocal pending
                    if pending:
                        pending -= 1
                        raise SystemExit('clock after empty group wait')
                    return now

                stream = SimpleNamespace(fileno=lambda: 73, close=lambda: None)
                child = SimpleNamespace(pid=leader, stdout=stream, stderr=stream)
                mocks.enter_context(patch.object(self.api, '_RuntimeGuard', Guard))
                mocks.enter_context(patch.object(self.api, '_RuntimeTrace', return_value=trace))
                mocks.enter_context(patch.object(os, "pidfd_open", side_effect=ProcessLookupError))
                mocks.enter_context(patch.object(self.api.fcntl, 'fcntl', return_value=255))
                mocks.enter_context(patch.object(self.api, '_launch_native', return_value=child))
                mocks.enter_context(patch.object(self.api.selectors, 'DefaultSelector'))
                mocks.enter_context(patch.object(self.api.os, 'set_blocking'))
                mocks.enter_context(patch.object(trace, 'drain', side_effect=drain))
                mocks.enter_context(patch.object(trace, 'kill_and_reap', side_effect=retire_at_window))
                # Keep a cleanup receipt even when the empty-group proof succeeds.
                mocks.enter_context(patch.object(trace, 'receipt', side_effect=OSError('binding receipt')))
                mocks.enter_context(patch.object(trace, 'close'))
                numeric = mocks.enter_context(patch.object(self.api, '_signal_group'))
                mocks.enter_context(patch.object(self.api, 'time', SimpleNamespace(monotonic=clock, sleep=self.fail)))
                group_wait = mocks.enter_context(patch.object(trace, '_wait_owned', side_effect=wait))
                with self.assertRaises(KeyboardInterrupt) as caught:
                    self.run_mocked_native(['/proc/self/fd/71'], cwd=work, deadline=120, limits=self.small_limits(),
                                         stdout_path=work/'out', stderr_path=work/'err', runtime_guard=Guard())
                self.assertIs(caught.exception, primary)
                numeric.assert_not_called()
                self.assertEqual(group_wait.call_count, 1)
                self.assertEqual(group_wait.call_args.args, (-leader, os.WNOHANG | trace._WALL))
                receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                self.assertEqual((receipt['status'], receipt['exit_code']), ('FAIL', 0))
                cleanup = receipt['cleanup_failure']
                self.assertEqual(cleanup['reaping_verified'], window in (
                    'expired entry', 'timely completion', 'interrupted timely completion', 'interrupted cutoff completion'))
                if window.startswith('interrupted') or window == 'timestamp unavailable':
                    self.assertIn(('kill_and_reap', 'SystemExit'),
                                  [(row['stage'], row['exception_type']) for row in cleanup['errors']])
                self.assertIsNone(cleanup['unreaped_leader_pid'])
                self.assertEqual(cleanup['remaining_tracee_ids'], [])

    def test_leader_pin_handoff_closes_acquired_fd_before_propagating_sigint(self):
        importlib.import_module("queue")
        pid = 42001
        for window, interrupt_restore, fail_close in (
                ("popen", False, False), ("pin", False, False), ("pin", True, True)):
            with self.subTest(window=window, interrupt_restore=interrupt_restore, fail_close=fail_close):
                work = self.work / f"{window}-{fail_close}"
                work.mkdir()
                first = KeyboardInterrupt("pin handoff")
                second = SystemExit("SIGINT during restoration")
                delivered = []
                pin = None
                pin_closed = False
                real_close, install = os.close, signal.signal

                def interrupt(signum, frame):
                    delivered.append(signum)
                    raise first if len(delivered) == 1 else second

                def install_handler(signum, handler):
                    previous = install(signum, handler)
                    # Inject the second SIGINT only on the pin handoff's restoration.
                    if interrupt_restore and handler is interrupt and len(delivered) == 1:
                        signal.raise_signal(signal.SIGINT)
                    return previous

                def open_pin(target):
                    nonlocal pin
                    self.assertEqual(target, pid)
                    pin = os.open(os.devnull, os.O_RDONLY)
                    if window == "pin":
                        signal.raise_signal(signal.SIGINT)
                    return pin

                def launch(*args, **kwargs):
                    if window == "popen":
                        signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
                    return child

                def close(fd):
                    nonlocal pin_closed
                    real_close(fd)
                    if fd == pin:
                        self.assertFalse(pin_closed)
                        pin_closed = True
                        if fail_close: raise OSError(5, "pin close")

                stream = SimpleNamespace(close=lambda: None, fileno=self.fail)
                child = SimpleNamespace(pid=pid, stdout=stream, stderr=stream)
                usage = SimpleNamespace(ru_maxrss=0, ru_utime=0, ru_stime=0)
                previous = install(signal.SIGINT, interrupt)
                mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})
                try:
                    with patch.object(signal, "signal", side_effect=install_handler), \
                         patch.object(self.api, "_launch_native", side_effect=launch), \
                         patch.object(os, "pidfd_open", side_effect=open_pin), patch.object(os, "close", side_effect=close), \
                         patch.object(signal, "pidfd_send_signal", return_value=None), \
                         patch.object(self.api, "_signal_group") as stop, \
                         patch.object(os, "wait4", return_value=(pid, signal.SIGKILL, usage)) as wait, \
                         patch.object(os, "waitid", return_value=SimpleNamespace(si_pid=pid)) as observe, \
                         patch.object(self.api, "_group_usage", return_value=(0, 0, [pid])), \
                         self.assertRaises(KeyboardInterrupt) as caught:
                        self.run_mocked_native([sys.executable, "-c", "pass"], cwd=work, deadline=time.monotonic()+5,
                            limits=self.small_limits(), stdout_path=work/"out", stderr_path=work/"err")
                    self.assertIs(caught.exception, first)
                    self.assertIs(signal.getsignal(signal.SIGINT), interrupt)
                    self.assertNotIn(signal.SIGINT, signal.pthread_sigmask(signal.SIG_BLOCK, ()))
                    stop.assert_called_once_with(pid, signal.SIGKILL)
                    observe.assert_called_once_with(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                    wait.assert_called_once_with(pid, os.WNOHANG)
                    self.assertTrue(pin_closed, "returned leader pin remained open after cancellation")
                    self.assertEqual(delivered, [signal.SIGINT] * (2 if interrupt_restore else 1))
                    receipt = json.loads((work/"out.receipt.json").read_bytes())
                    self.assertEqual(receipt["status"], "FAIL")
                    if fail_close:
                        errors = receipt["cleanup_failure"]["errors"]
                        self.assertEqual([(e["stage"], e["exception_type"]) for e in errors],
                            [("leader_pidfd_restore", "SystemExit"), ("leader_pidfd_close", "OSError")])
                finally:
                    signal.pthread_sigmask(signal.SIG_SETMASK, mask)
                    install(signal.SIGINT, previous)
                    if pin is not None and not pin_closed:
                        real_close(pin)

    def test_interrupted_direct_wait_retries_only_on_the_live_original_leader_pin(self):
        importlib.import_module("queue")
        receipts = self.capture_command_receipts()
        leader, first, second = 42001, 42002, 42003
        flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
        usage = SimpleNamespace(ru_maxrss=3, ru_utime=1, ru_stime=0)
        sibling_usage = SimpleNamespace(ru_maxrss=9, ru_utime=2, ru_stime=0)
        signal_faults = ("SIGINT before", "SIGINT after", "cleanup SIGINT after")
        for capability in ("group", "leader", "missing"):
            for fault in ("before", "consumed", "probe failure", "probe cancellation", "probe cutoff", *signal_faults):
                with self.subTest(capability=capability, fault=fault), ExitStack() as stack:
                    work = self.work / (capability + "-" + fault)
                    work.mkdir()
                    primary, secondary = KeyboardInterrupt("final leader wait"), SystemExit("descriptor observation")
                    normal_signal = fault in ("SIGINT before", "SIGINT after")
                    siblings, calls, proofs = [] if normal_signal else [first, second], [], []
                    final_started = consumed = False
                    now = [100.0]
                    pin = None

                    def open_pin(pid):
                        nonlocal pin
                        self.assertEqual(pid, leader)
                        if capability == "missing":
                            raise OSError(errno.EMFILE, "descriptor unavailable")
                        pin = os.open(os.devnull, os.O_RDONLY)
                        return pin

                    def probe_group(fd, signum, info, mode):
                        self.assertEqual((fd, signum, info, mode), (pin, 0, None, self.api._PIDFD_SIGNAL_PROCESS_GROUP))
                        if capability == "leader":
                            raise OSError(errno.EINVAL, "leader-only kernel")

                    def fail_setup():
                        if normal_signal:
                            return 71
                        raise self.api._Failure("deadline_exceeded")

                    def census(pgid):
                        self.assertEqual(pgid, leader)
                        self.assertFalse(final_started, "Numeric group lookup after an ambiguous final wait")
                        return 0, 0, [leader, *siblings]

                    def signal_group(pgid, signum):
                        self.assertEqual((pgid, signum), (leader, signal.SIGKILL))
                        self.assertFalse(final_started, "Signal addressed a released number")

                    def observe(kind, target, options):
                        self.assertEqual(options, flags)
                        self.assertEqual(kind, os.P_PID)
                        self.assertFalse(final_started)
                        self.assertIn(target, [leader, *siblings])
                        return SimpleNamespace(si_pid=target)

                    def consume_pin(fd, expected_pid, mode):
                        nonlocal consumed
                        self.assertEqual((fd, expected_pid, mode), (pin, leader, os.WNOHANG))
                        self.assertTrue(final_started)
                        self.assertLess(now[0], 105)
                        proofs.append(fd)
                        if consumed:
                            raise ChildProcessError("Original child was already collected")
                        if fault == "probe failure":
                            raise OSError(errno.EIO, "Descriptor read failed")
                        if fault == "probe cancellation" and len(proofs) == 1:
                            raise secondary
                        consumed = True
                        return leader, 0, usage

                    def wait(target, options):
                        nonlocal final_started, consumed
                        self.assertEqual(options, os.WNOHANG)
                        self.assertGreater(target, 0, "A group wait can select a replacement")
                        calls.append(target)
                        if target in siblings:
                            self.assertFalse(final_started)
                            siblings.remove(target)
                            return target, signal.SIGKILL, sibling_usage
                        self.assertEqual(target, leader)
                        self.assertEqual(siblings, [], "The leader must retain the number until both siblings are collected")
                        if not final_started:
                            final_started = True
                            if fault in signal_faults:
                                if fault == "SIGINT before":
                                    signal.raise_signal(signal.SIGINT)
                                consumed = True
                                if fault != "SIGINT before":
                                    signal.raise_signal(signal.SIGINT)
                                return leader, 0, usage
                            consumed = fault == "consumed"
                            if fault == "probe cutoff":
                                now[0] = 106.0
                            raise primary
                        self.fail("A numeric wait must never follow the ambiguous final wait")

                    stream = SimpleNamespace(fileno=fail_setup, close=lambda: None)
                    proc = SimpleNamespace(pid=leader, stdout=stream, stderr=stream)
                    stack.enter_context(patch.object(self.api, "_launch_native", return_value=proc))
                    stack.enter_context(patch.object(os, "pidfd_open", side_effect=open_pin))
                    stack.enter_context(patch.object(signal, "pidfd_send_signal", side_effect=probe_group))
                    stack.enter_context(patch.object(os, "waitid", side_effect=observe))
                    stack.enter_context(patch.object(self.api, "_wait_terminal_pidfd", side_effect=consume_pin, create=True))
                    stack.enter_context(patch.object(os, "getpgid", return_value=leader))
                    stack.enter_context(patch.object(os, "wait4", side_effect=wait))
                    stack.enter_context(patch.object(self.api, "_group_usage", side_effect=census))
                    stack.enter_context(patch.object(self.api, "_signal_group", side_effect=signal_group))
                    if fault in signal_faults:
                        def interrupt(signum, frame):
                            raise primary
                        previous = signal.signal(signal.SIGINT, interrupt)
                        stack.callback(signal.signal, signal.SIGINT, previous)
                    if normal_signal:
                        stack.enter_context(patch.object(os, "set_blocking"))
                        selector = stack.enter_context(patch.object(self.api.selectors, "DefaultSelector"))
                        selector.return_value.__enter__.return_value.select.return_value = []
                    def advance(delay):
                        now[0] += delay
                    stack.enter_context(patch.object(self.api, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=advance)))
                    with self.assertRaises(KeyboardInterrupt) as caught:
                        self.run_mocked_native([sys.executable,"-c","pass"], cwd=work, deadline=105,
                            limits=self.small_limits(), stdout_path=work/"out", stderr_path=work/"err")
                    self.assertIs(caught.exception, primary)
                    recovered = fault in signal_faults or (capability != "missing" and fault in ("before", "probe cancellation"))
                    self.assertEqual(calls, [leader] if normal_signal else [first, second, leader])
                    expect_probe = capability != "missing" and fault != "probe cutoff" and fault not in signal_faults
                    self.assertEqual(bool(proofs), expect_probe)
                    saved = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                    self.assertEqual((saved["status"], saved["exit_code"], saved["final_maxrss_bytes"]),
                                     ("FAIL", 0 if recovered else None, 3072 if recovered else None))
                    known_empty = recovered or (fault == "consumed" and capability != "missing")
                    if fault in signal_faults:
                        self.assertTrue(consumed)
                        self.assertIs(signal.getsignal(signal.SIGINT), interrupt)
                    if normal_signal:
                        self.assertNotIn("cleanup_failure", saved)
                    else:
                        self.assertEqual(saved["cleanup_failure"]["group_exit_verified"], known_empty)
                        if fault in signal_faults:
                            self.assertIsNone(saved["cleanup_failure"]["unreaped_leader_pid"])
                            self.assertNotIn("leader_wait", [row["stage"] for row in saved["cleanup_failure"]["errors"]])
                    if pin is not None:
                        with self.assertRaises(OSError):
                            os.fstat(pin)

        # Losing the leader before the final consuming wait also invalidates
        # numeric group operations. Only the original group pin may be used.
        for lost_at, pin_result in (("observation", "delivered"), ("first census", "retry"),
                                    ("first census with sibling", "refused"), ("second census", "empty"),
                                    ("observation", "retry cutoff"), ("first census", "no group pin")):
            with self.subTest(lost_at=lost_at, pin_result=pin_result), ExitStack() as stack:
                work = self.work / f"{lost_at}-{pin_result}"
                work.mkdir()
                stream = SimpleNamespace(fileno=lambda: 71, close=lambda: None)
                proc = SimpleNamespace(pid=leader, stdout=stream, stderr=stream)
                pin = os.open(os.devnull, os.O_RDONLY)
                now, numeric_signals, pinned_signals, scans = [100.0], [], [], []
                stack.enter_context(patch.object(self.api, "_launch_native", return_value=proc))
                stack.enter_context(patch.object(os, "pidfd_open", return_value=pin))
                stack.enter_context(patch.object(os, "set_blocking"))
                selector = stack.enter_context(patch.object(self.api.selectors, "DefaultSelector"))
                selector.return_value.__enter__.return_value.select.return_value = []

                def observe(kind, target, options):
                    self.assertEqual((kind, target, options), (os.P_PID, leader, flags))
                    if lost_at == "observation":
                        raise ChildProcessError("Original leader no longer waitable")
                    return SimpleNamespace(si_pid=target)

                def census(pgid):
                    self.assertEqual(pgid, leader)
                    self.assertLess(len(scans), 2 if lost_at == "second census" else 1)
                    self.assertNotEqual(lost_at, "observation")
                    scans.append(pgid)
                    if lost_at == "second census" and len(scans) == 1:
                        return 0, 0, [leader]
                    return 0, 0, [first] if lost_at == "first census with sibling" else []

                def numeric_signal(target, sig):
                    self.assertEqual((target, sig, lost_at, len(scans)), (leader, signal.SIGKILL, "second census", 1))
                    numeric_signals.append(sig)

                def pinned_signal(fd, sig, info, mode):
                    self.assertEqual((fd, info, mode), (pin, None, self.api._PIDFD_SIGNAL_PROCESS_GROUP))
                    if sig == 0:
                        if pin_result == "no group pin":
                            raise OSError(errno.EINVAL, "No group pin")
                        return
                    self.assertEqual(sig, signal.SIGKILL)
                    pinned_signals.append(sig)
                    if pin_result == "refused":
                        raise OSError(errno.EINVAL, "Pin rejected")
                    if pin_result == "empty":
                        raise ProcessLookupError("No signalable member")
                    if pin_result in ("retry", "retry cutoff") and len(pinned_signals) == 1:
                        if pin_result == "retry cutoff":
                            now[0] += 5
                        raise SystemExit("Interrupted pinned delivery")

                stack.enter_context(patch.object(os, "waitid", side_effect=observe))
                stack.enter_context(patch.object(os, "wait4", side_effect=lambda *_: self.fail("No proven numeric waiter")))
                stack.enter_context(patch.object(self.api, "_group_usage", side_effect=census))
                stack.enter_context(patch.object(self.api, "_signal_group", side_effect=numeric_signal))
                stack.enter_context(patch.object(signal, "pidfd_send_signal", side_effect=pinned_signal))
                stack.enter_context(patch.object(self.api, "time", SimpleNamespace(
                    monotonic=lambda: now[0], sleep=lambda delay: now.__setitem__(0, now[0] + delay))))
                with self.assertRaises(SystemExit if pin_result.startswith("retry") else self.api._Failure):
                    self.run_mocked_native([sys.executable, "-c", "pass"], cwd=work, deadline=105,
                        limits=self.small_limits(), stdout_path=work/"out", stderr_path=work/"err")
                self.assertEqual(numeric_signals, [signal.SIGKILL] if lost_at == "second census" else [])
                self.assertEqual(len(pinned_signals), {"retry": 2, "no group pin": 0}.get(pin_result, 1))
                saved = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                self.assertEqual((saved["status"], saved["exit_code"], saved["final_maxrss_bytes"]),
                                 ("FAIL", None, None))
                self.assertFalse(saved["cleanup_failure"]["group_exit_verified"])

    @unittest.skipUnless(os.environ.get("OMNIGENIS_QUALIFY_PINNED_RUNTIME") == "1",
                         "Pinned-runtime qualification NOT_RUN; set OMNIGENIS_QUALIFY_PINNED_RUNTIME=1")
    def test_interrupted_group_delivery_reaps_the_leader_and_its_live_descendant(self):
        def exercise(work, force_leader_only):
            self._outcome = None
            _fixture_adopt_orphans()
            first = KeyboardInterrupt("leader observation before consumption")
            second = SystemExit("first group stop before delivery")
            real_wait4, real_waitid = os.wait4, os.waitid
            real_send, real_stop = signal.pidfd_send_signal, self.api._signal_group
            peek = os.WEXITED | os.WNOHANG | os.WNOWAIT
            statuses, attempts = {}, []
            group_capable = False
            leader = descendant = None
            reader, writer = os.pipe()
            launched = None
            real_launch = self.api._launch_native

            def launch(*args, **kwargs):
                nonlocal launched
                proc = real_launch(*args, **kwargs)
                launched = proc.pid
                return proc

            def interrupt_observation(pid):
                nonlocal leader, descendant
                self.assertTrue(_fixture_poll([reader], 3).get(reader, 0) & select.POLLIN)
                self.assertEqual(pid, launched)
                leader = pid
                descendant = int(os.read(reader, 32))
                self.assertNotEqual(descendant, leader)
                self.assertEqual(os.getpgid(descendant), leader)
                raise first

            def wait4(target, flags):
                self.assertEqual(flags, os.WNOHANG)
                self.assertGreater(target, 0)
                self.assertNotIn(leader, statuses, "Wait issued after final leader status")
                self.assertIsNotNone(descendant)
                pid, status, usage = real_wait4(target, flags)
                if pid:
                    statuses[pid] = os.waitstatus_to_exitcode(status)
                return pid, status, usage

            def waitid(kind, target, flags):
                if kind == os.P_PID and descendant is None:
                    self.assertEqual(flags, peek)
                    interrupt_observation(target)
                return real_waitid(kind, target, flags)

            def stop_group(pgid, sig):
                self.assertEqual((pgid, sig), (leader, signal.SIGKILL))
                self.assertNotIn(leader, statuses)
                # ECHILD would disprove retained numeric identity. A running or
                # waitable terminal leader still owns this exact process group.
                observed = real_waitid(os.P_PID, leader, peek)
                self.assertTrue(observed is None or observed.si_pid == leader)
                self.assertEqual(os.getpgid(leader), pgid)
                attempts.append("retained leader")
                if len(attempts) == 1:
                    raise second
                real_stop(pgid, sig)

            def send(fd, sig, info=None, flags=0):
                nonlocal group_capable
                if sig == 0 and flags == 0:
                    self.assertIsNone(leader)
                    self.assertIsNone(info)
                    expected = os.getpid() if launched is None else launched
                    if not os.path.samestat(os.fstat(fd), os.stat(f"/proc/{expected}")):
                        fields = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
                        self.assertEqual([int(line.split()[1]) for line in fields if line.startswith("Pid:")],
                                         [expected])
                    return real_send(fd, sig, info, flags)
                if sig == 0:
                    self.assertEqual(flags, self.api._PIDFD_SIGNAL_PROCESS_GROUP)
                    if force_leader_only:
                        raise OSError(errno.EINVAL, "fixture kernel supports only a leader pidfd")
                    result = real_send(fd, sig, info, flags)
                    group_capable = True
                    return result
                self.assertTrue(group_capable)
                self.assertEqual((sig, flags), (signal.SIGKILL, self.api._PIDFD_SIGNAL_PROCESS_GROUP))
                attempts.append("pinned group")
                if len(attempts) == 1:
                    raise second
                return real_send(fd, sig, info, flags)

            script = ("import os, sys, time\n"
                      "child = os.fork()\n"
                      "if child == 0: os.write(int(sys.argv[1]), str(os.getpid()).encode())\n"
                      "time.sleep(30)\n")
            try:
                with patch.object(os, "wait4", side_effect=wait4), patch.object(os, "waitid", side_effect=waitid), \
                     patch.object(self.api, "_launch_native", side_effect=launch), \
                     patch.object(self.api, "_signal_group", side_effect=stop_group), \
                     patch.object(signal, "pidfd_send_signal", side_effect=send), \
                     self.assertRaises(KeyboardInterrupt) as caught:
                    self.api._run_native([sys.executable, "-I", "-c", script, str(writer)],
                        cwd=work, deadline=time.monotonic()+10, limits=self.small_limits(wall=10),
                        stdout_path=work/"out", stderr_path=work/"err", pass_fds=(writer,))
                self.assertIs(caught.exception, first)
                # Verify both consumed statuses before fallback can collect either.
                self.assertEqual(statuses, {leader: -signal.SIGKILL, descendant: -signal.SIGKILL})
                route = "full pin" if group_capable else "retained leader"
                self.assertEqual(attempts, ["retained leader", "retained leader"])
                receipt = json.loads((work/"out.receipt.json").read_bytes())
                self.assertEqual((receipt["status"], receipt["exit_code"]), ("FAIL", -signal.SIGKILL))
                self.assertTrue(receipt["cleanup_failure"]["group_exit_verified"])
                (work/"route").write_text(route)
            finally:
                os.close(reader)
                os.close(writer)

        for force_leader_only in (False, True):
            work = self.work / ("leader-only" if force_leader_only else "host")
            work.mkdir()
            self.assertEqual(_run_fixture_watchdog(lambda: exercise(work, force_leader_only), budget=15),
                             ("pass", 0))
            if (work/"route").read_text() == "retained leader":
                break  # A leader-only kernel has already exercised its native route.

    @_fixture_group_capable_pin()
    def test_interrupted_child_wait_requires_fresh_membership_evidence(self):
        importlib.import_module("queue")
        receipts = self.capture_command_receipts()
        leader, adopted = 42001, 42002
        usage = SimpleNamespace(ru_maxrss=0, ru_utime=0, ru_stime=0)
        for late in (False, True):
            with self.subTest(late=late):
                work = self.work / str(late)
                work.mkdir()
                cancellation = SystemExit("wait returned no status")
                now, pending = 100, [leader, adopted]

                def fail_setup():
                    raise self.api._Failure("deadline_exceeded")

                def wait(target, flags):
                    nonlocal now
                    self.assertEqual(flags, os.WNOHANG)
                    child = adopted if adopted in pending else leader
                    self.assertEqual(target, child)
                    pending.remove(child)
                    if child == adopted:
                        now = 106 if late else 101
                        raise cancellation
                    return child, signal.SIGKILL, usage

                stream = SimpleNamespace(fileno=fail_setup, close=lambda: None)
                proc = SimpleNamespace(pid=leader, stdout=stream, stderr=stream)
                with patch.object(self.api, "_launch_native", return_value=proc), \
                     patch.object(self.api, "_signal_group"), patch.object(self.api.os, "wait4", side_effect=wait), \
                     patch.object(os, "waitid", side_effect=lambda k,p,f: SimpleNamespace(si_pid=p)), \
                     patch.object(os, "getpgid", return_value=leader), \
                     patch.object(self.api, "_group_usage", side_effect=lambda _: (0, 0, pending.copy())) as scan, \
                     patch.object(self.api.time, "monotonic", side_effect=lambda: now), patch.object(self.api.time, "sleep"), \
                     self.assertRaises(SystemExit) as caught:
                    self.run_mocked_native([sys.executable, "-c", "pass"], cwd=work, deadline=105,
                        limits=self.small_limits(), stdout_path=work/"out", stderr_path=work/"err")
                self.assertIs(caught.exception, cancellation)
                self.assertEqual(pending, [leader] if late else [])
                self.assertEqual(scan.call_count, 1 if late else 3)
                receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                self.assertEqual((receipt["status"], receipt["exit_code"]), ("FAIL", None if late else -signal.SIGKILL))
                failure = receipt["cleanup_failure"]
                self.assertIn("group_child_wait", [row["stage"] for row in failure["errors"]])
                self.assertEqual(failure["remaining_group_member_ids"], None if late else [])
                self.assertEqual(failure["remaining_group_members"], None if late else 0)
                self.assertEqual(failure["group_exit_verified"], not late)

    def test_trace_receipt_failure_still_closes_trace_and_stores_command_receipt(self):
        importlib.import_module("queue")
        class Guard:
            executable_fd, loader_fd = 71, 72

        for failure_at in ("stdout", "binding", "close"):
            with self.subTest(failure_at=failure_at):
                work = self.work / failure_at
                work.mkdir()
                first, second = KeyboardInterrupt("first"), SystemExit("second")
                stages = []
                binding = {"status": "FAIL", "tracees_created": 2}

                def fileno():
                    raise self.api._Failure("deadline_exceeded")

                def close_stdout():
                    stages.append("stdout")
                    if failure_at == "stdout":
                        raise first

                def trace_receipt():
                    stages.append("binding")
                    if failure_at != "close":
                        raise second if failure_at == "stdout" else first
                    return binding

                def close_trace():
                    stages.append("close")
                    raise first if failure_at == "close" else second

                stdout = SimpleNamespace(fileno=fileno, close=close_stdout)
                proc = SimpleNamespace(pid=42001, stdout=stdout, stderr=SimpleNamespace(close=lambda: stages.append("stderr")))
                trace = SimpleNamespace(leader=proc.pid, leader_exit=0, leader_usage=None, tids=set(),
                    start=lambda _: None, kill_and_reap=lambda _: None, receipt=trace_receipt, close=close_trace)
                with patch.object(self.api, "_RuntimeGuard", Guard), patch.object(self.api, "_RuntimeTrace", return_value=trace), \
                     patch.object(os, "pidfd_open", side_effect=ProcessLookupError), \
                     patch.object(self.api.fcntl, "fcntl", return_value=255), patch.object(self.api, "_signal_group"), \
                     patch.object(self.api, "_launch_native", return_value=proc), \
                     patch.object(self.api.time, "monotonic", return_value=100), self.assertRaises(KeyboardInterrupt) as caught:
                    self.run_mocked_native(["/proc/self/fd/71"], cwd=work, deadline=105, limits=self.small_limits(),
                        stdout_path=work/"out", stderr_path=work/"err", runtime_guard=Guard())
                self.assertIs(caught.exception, first)
                self.assertEqual(stages, ["stdout", "stderr", "binding", "close"])
                receipt = json.loads((work/"out.receipt.json").read_bytes())
                self.assertEqual((receipt["status"], receipt["diagnostic"]), ("FAIL", "deadline_exceeded"))
                self.assertEqual(receipt["runtime_binding"], binding if failure_at == "close" else
                                 {"status": "FAIL", "complete": False, "role": "LOCAL_CONTROL"})
                expected = {"stdout": ["stdout_close", "trace_receipt", "trace_close"],
                            "binding": ["trace_receipt", "trace_close"], "close": ["trace_close"]}
                self.assertEqual([row["stage"] for row in receipt["cleanup_failure"]["errors"]], expected[failure_at])

    def test_signal_retry_clock_failure_preserves_retirement_cutoff(self):
        importlib.import_module("queue")
        receipts = self.capture_command_receipts()
        class Guard:
            executable_fd, loader_fd = 71, 72

        pid, adopted, cutoff = 42001, 42002, 105
        usage = SimpleNamespace(ru_maxrss=0, ru_utime=0, ru_stime=0)
        for traced in (False, True):
            for already_reaped in (False, True):
                outcomes = ("recovered", "unavailable", "at_cutoff", "known_cutoff", "past_cutoff")
                if not already_reaped:
                    outcomes += ("crossed_after_cutoff_read", "second_signal_interrupted")
                for outcome in outcomes:
                    with self.subTest(traced=traced, already_reaped=already_reaped, outcome=outcome), ExitStack() as m:
                        work = self.work / f"signal-{traced}-{already_reaped}-{outcome}"
                        work.mkdir()
                        first, second = KeyboardInterrupt("group signal"), SystemExit("clock")
                        initial = self.api._Failure("deadline_exceeded")
                        sent, reads, waits, scans, tid_signals = [], [], [], [], []
                        trace_after_exit = traced and already_reaped
                        retirement_deadlines, terminal_signals = [], []
                        released = False
                        def clock():
                            if retirement_deadlines:
                                reads.append(None)
                                self.assertLessEqual(len(reads), 12, "unbounded retirement clock retries")
                                if outcome == "unavailable" and len(reads) <= 2:
                                    raise second
                                if outcome in ("recovered", "at_cutoff") and len(reads) == 1:
                                    raise second
                                return (101 if outcome == "recovered" else
                                        cutoff + 1 if outcome == "past_cutoff" else cutoff)
                            if not sent:
                                return 100
                            reads.append(None)
                            self.assertLessEqual(len(reads), 12, "unbounded retirement clock retries")
                            if outcome == "known_cutoff":
                                return cutoff
                            if outcome == "past_cutoff":
                                return cutoff + 1
                            if outcome == "crossed_after_cutoff_read":
                                return cutoff if len(reads) == 1 else cutoff + 1
                            if outcome == "second_signal_interrupted":
                                return 101 if len(sent) == 1 else cutoff
                            # A known-reaped leader forbids a second group signal, so its
                            # first clock probe after SIGKILL is already retirement entry.
                            failures = 1 if already_reaped else 2
                            if len(reads) <= failures or outcome == "unavailable":
                                raise second
                            return cutoff if outcome == "at_cutoff" else 101
                        def stop(group, signum):
                            if not traced and scans:
                                self.assertFalse(released, "group signal after leader release")
                                terminal_signals.append((group, signum))
                                return
                            sent.append((group, signum))
                            raise first if len(sent) == 1 else second
                        def wait(target, flags):
                            nonlocal released
                            if not traced:
                                self.assertEqual((target, flags), (pid, os.WNOHANG))
                                self.assertFalse(released, "second wait against the released leader")
                                released = True
                                waits.append(target)
                                return pid, 0 if already_reaped else signal.SIGKILL, usage
                            if retirement_deadlines:
                                self.assertEqual((target, flags), (-pid, os.WNOHANG | trace._WALL))
                                waits.append(target)
                                raise ChildProcessError
                            if not sent:
                                self.assertEqual((target, flags), (pid, os.WNOHANG))
                                return pid, 0, usage
                            self.assertEqual(flags, os.WNOHANG | (trace._WALL if traced else 0))
                            self.assertEqual(target, -pid)
                            waits.append(target)
                            if len(waits) == 1:
                                return adopted if already_reaped else pid, signal.SIGKILL, usage
                            raise ChildProcessError
                        def members(group):
                            if not traced:
                                self.assertFalse(released, "post-release group census")
                                scans.append(group)
                                return 0, 0, [pid]
                            if not sent:
                                raise initial
                            scans.append(group)
                            return 0, 0, []
                        def fileno():
                            if not already_reaped:
                                raise initial
                            return 7
                        trace = self.api._RuntimeTrace.__new__(self.api._RuntimeTrace)
                        trace.tids, trace.owned_tids = set(), set()
                        trace.leader_exit, trace.leader_usage = None, None
                        def drain():
                            trace.tids.clear()
                            trace.leader_exit, trace.leader_usage = 0, usage
                            return 1
                        stream = SimpleNamespace(fileno=fileno, close=lambda: None)
                        child = SimpleNamespace(pid=pid, stdout=stream, stderr=stream)
                        m.enter_context(patch.object(self.api, "_launch_native", return_value=child))
                        selector = m.enter_context(patch.object(self.api.selectors, "DefaultSelector"))
                        selector.return_value.__enter__.return_value.select.return_value = []
                        m.enter_context(patch.object(self.api.os, "set_blocking"))
                        m.enter_context(patch.object(self.api.os, "wait4", side_effect=wait))
                        m.enter_context(patch.object(self.api.os, "kill", side_effect=lambda *args: tid_signals.append(args)))
                        numeric = m.enter_context(patch.object(self.api, "_signal_group", side_effect=stop))
                        if not traced:
                            pins = []
                            def peek(kind, target, options):
                                self.assertEqual((kind, target, options),
                                                 (os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT))
                                self.assertFalse(released, "numeric peek after consuming leader")
                                return SimpleNamespace(si_pid=pid, si_code=os.CLD_EXITED, si_status=0)

                            def after_wait():
                                self.assertTrue(released)
                                retirement_deadlines.append(cutoff)
                                raise initial

                            m.enter_context(patch.object(os, "waitid", side_effect=peek))
                            if already_reaped:
                                selector.return_value.__enter__.return_value.get_map.side_effect = after_wait

                            def open_pin(child_pid):
                                self.assertEqual(child_pid, pid)
                                pins.append(os.open(os.devnull, os.O_RDONLY))
                                return pins[-1]

                            def send_pin(fd, sig, info, flags):
                                self.assertEqual((fd, info, flags),
                                                 (pins[0], None, self.api._PIDFD_SIGNAL_PROCESS_GROUP))
                                if sig:
                                    stop(pid, sig)

                            m.enter_context(patch.object(os, "pidfd_open", side_effect=open_pin))
                            m.enter_context(patch.object(signal, "pidfd_send_signal", side_effect=send_pin))
                        m.enter_context(patch.object(self.api, "_group_usage", side_effect=members))
                        m.enter_context(patch.object(self.api, "time", SimpleNamespace(monotonic=clock, sleep=self.fail)))
                        if traced:
                            m.enter_context(patch.object(self.api, "_RuntimeGuard", Guard))
                            m.enter_context(patch.object(self.api, "_RuntimeTrace", return_value=trace))
                            m.enter_context(patch.object(os, "pidfd_open", side_effect=ProcessLookupError))
                            m.enter_context(patch.object(self.api.fcntl, "fcntl", return_value=255))
                            m.enter_context(patch.object(trace, "_wait_owned",
                                                        side_effect=lambda target, flags, **opts: wait(target, flags)))
                            m.enter_context(patch.object(trace, "drain", side_effect=drain))
                            m.enter_context(patch.object(trace, "receipt", return_value={}))
                            m.enter_context(patch.object(trace, "close"))
                            original_retire = trace.kill_and_reap
                            def retire_trace(deadline, **kwargs):
                                if trace_after_exit:
                                    retirement_deadlines.append(deadline)
                                return original_retire(deadline, **kwargs)
                            retire = m.enter_context(patch.object(trace, "kill_and_reap", side_effect=retire_trace))
                        expected = (second if outcome in ("recovered", "unavailable", "at_cutoff")
                                    else initial) if already_reaped else first
                        with self.assertRaises(type(expected)) as caught:
                            self.run_mocked_native(["/proc/self/fd/71"], cwd=work, deadline=cutoff,
                                limits=self.small_limits(), stdout_path=work/"out", stderr_path=work/"err",
                                runtime_guard=Guard() if traced else None)
                        self.assertIs(caught.exception, expected)
                        if already_reaped and not traced:
                            self.assertTrue(released)
                            self.assertEqual(waits, [pid])
                            self.assertEqual(terminal_signals, [(pid, signal.SIGKILL)])
                            self.assertEqual(scans, [pid, pid])
                            self.assertEqual(sent, [])
                            receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                            self.assertEqual((receipt["status"], receipt["diagnostic"], receipt["exit_code"]),
                                             ("FAIL", initial.code, 0))
                            self.assertIsNone(receipt.get("cleanup_failure", {}).get("unreaped_leader_pid"))
                            continue
                        if trace_after_exit:
                            numeric.assert_not_called()
                            self.assertEqual(tid_signals, [])
                            self.assertEqual(retirement_deadlines, [cutoff])
                            self.assertEqual(waits, [] if outcome == "unavailable" else [-pid])
                            self.assertEqual(trace.retirement_verified, outcome != "unavailable")
                            receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                            self.assertEqual((receipt["status"], receipt["diagnostic"], receipt["exit_code"]),
                                             ("FAIL", initial.code, 0))
                            if expected is second:
                                failure = receipt["cleanup_failure"]
                                self.assertEqual(failure["reaping_verified"], outcome != "unavailable")
                                self.assertIsNone(failure["unreaped_leader_pid"])
                            continue
                        recovered = outcome == "recovered" or (
                            outcome == "known_cutoff" and not traced and not already_reaped)
                        if already_reaped:
                            numeric.assert_not_called()
                        self.assertEqual(sent, [(pid, signal.SIGKILL)] * (
                            2 if outcome == "second_signal_interrupted" else 1))
                        self.assertEqual(waits, ([-pid, -pid] if traced else [pid]) if recovered else [])
                        if not traced:
                            self.assertEqual(terminal_signals, [(pid, signal.SIGKILL)] if recovered else [])
                        self.assertEqual(scans, [pid, pid] if recovered and not traced else [])
                        self.assertEqual(tid_signals, [(pid, signal.SIGKILL)] if recovered and traced and not already_reaped else [])
                        if traced and recovered:
                            self.assertEqual(retire.call_args.args, (cutoff,))
                        receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                        failure = receipt["cleanup_failure"]
                        self.assertEqual((receipt["status"], receipt["diagnostic"]), ("FAIL", initial.code))
                        self.assertEqual(receipt["exit_code"], 0 if already_reaped else -signal.SIGKILL if recovered else None)
                        self.assertEqual(failure["unreaped_leader_pid"], None if already_reaped or recovered else pid)
                        self.assertEqual(failure["reaping_verified"] if traced else failure["group_exit_verified"], recovered)

    def test_untraced_expired_entry_confirms_group_after_adopted_wait(self):
        importlib.import_module("queue")
        for pin in ("missing", "leader only"):
            for survivor in ("none", "exits on signal", "adopted", "missed by first census", "late census"):
                with self.subTest(pin=pin, survivor=survivor):
                    self.exercise_retained_group(pin, survivor)
        receipts = self.capture_command_receipts()
        pid, worker = 42001, 42002
        usage = SimpleNamespace(ru_maxrss=0, ru_utime=0, ru_stime=0)
        for outcome in ("empty", "survivor", "interrupted", "timely", "wait_crosses",
                        "scan_crosses", "expired_entry"):
            with self.subTest(outcome=outcome, have_pin=True), ExitStack() as mocks:
                work = self.work / outcome
                work.mkdir()
                cutoff = 105.0
                clock = [100.0]
                live = {pid} if outcome == "empty" else {pid, worker}
                waits, signals = [], []
                cancelled = KeyboardInterrupt()
                initial = self.api._Failure("deadline_exceeded")

                def stop(group, sig):
                    self.assertEqual((group, sig), (pid, signal.SIGKILL))
                    self.assertIn(pid, live)
                    signals.append(sig)
                    clock[0] = (cutoff if outcome == "empty" else cutoff + 0.03
                                if outcome == "expired_entry" else cutoff - 0.05)

                def observe(kind, child, options):
                    self.assertEqual((kind, options), (os.P_PID, os.WEXITED | os.WNOHANG | os.WNOWAIT))
                    self.assertIn(pid, live, "numeric wait after release")
                    self.assertLessEqual(clock[0], cutoff)
                    if child == worker + 1:
                        return None
                    self.assertIn(child, live)
                    return SimpleNamespace(si_pid=child, si_code=os.CLD_KILLED, si_status=signal.SIGKILL)

                def wait(child, options):
                    self.assertEqual(options, os.WNOHANG)
                    self.assertLessEqual(clock[0], cutoff)
                    self.assertIn(pid, live)
                    if child == pid:
                        self.assertEqual(live, {pid})
                    live.remove(child)
                    waits.append(child)
                    if child == worker:
                        if outcome == "survivor":
                            live.add(worker + 1)
                        if outcome in ("wait_crosses", "interrupted"):
                            clock[0] = cutoff + 0.03
                        if outcome == "interrupted":
                            raise cancelled
                    return child, signal.SIGKILL, usage

                def members(group):
                    self.assertEqual(group, pid)
                    self.assertIn(pid, live, "group census after leader collection")
                    if outcome == "scan_crosses" and waits == [worker]:
                        clock[0] = cutoff + 0.03
                    return 0, 0, sorted(live)

                def sleep(delay):
                    self.assertGreater(delay, 0)
                    clock[0] += delay

                def fileno():
                    raise initial

                stream = SimpleNamespace(fileno=fileno, close=lambda: None)
                proc = SimpleNamespace(pid=pid, stdout=stream, stderr=stream)
                mocks.enter_context(patch.object(self.api, "_launch_native", return_value=proc))
                mocks.enter_context(patch.object(self.api.os, "pidfd_open",
                                                side_effect=lambda child: os.open(os.devnull, os.O_RDONLY)))
                mocks.enter_context(patch.object(self.api.signal, "pidfd_send_signal"))
                mocks.enter_context(patch.object(self.api, "_signal_group", side_effect=stop))
                mocks.enter_context(patch.object(self.api.os, "wait4", side_effect=wait))
                mocks.enter_context(patch.object(self.api.os, "waitid", side_effect=observe))
                mocks.enter_context(patch.object(self.api.os, "getpgid", return_value=pid))
                mocks.enter_context(patch.object(self.api, "_group_usage", side_effect=members))
                mocks.enter_context(patch.object(self.api, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep)))
                with self.assertRaises(KeyboardInterrupt if outcome == "interrupted" else self.api._Failure) as caught:
                    self.run_mocked_native([sys.executable, "-c", "pass"], cwd=work, deadline=130,
                                         limits=self.small_limits(wall=1), stdout_path=work/"out", stderr_path=work/"err")
                self.assertIs(caught.exception, cancelled if outcome == "interrupted" else initial)
                self.assertEqual(signals, [signal.SIGKILL])
                expected_waits = {"empty": [pid], "timely": [worker, pid], "expired_entry": []}
                self.assertEqual(waits, expected_waits.get(outcome, [worker]))
                receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                self.assertEqual(receipt["diagnostic"], "deadline_exceeded")
                if outcome in ("empty", "timely"):
                    self.assertEqual(receipt["exit_code"], -signal.SIGKILL)
                    self.assertNotIn("cleanup_failure", receipt)
                else:
                    failure = receipt["cleanup_failure"]
                    self.assertIsNone(receipt["exit_code"])
                    self.assertEqual(failure["unreaped_leader_pid"], pid)
                    self.assertFalse(failure["group_exit_verified"])
                    if outcome == "survivor":
                        self.assertEqual(set(failure["remaining_group_member_ids"]), {pid, worker + 1})

    def exercise_retained_group(self, pin, survivor):
        importlib.import_module("queue")
        receipts = self.capture_command_receipts()
        # Model a waitable leader. A wildcard group wait can return it first,
        # even when another member is still running or awaiting its own wait.
        pid, worker = 42001, 42002
        clock = [100.0]
        reserved = True
        member = survivor not in ("none", "late census")
        dying = False
        signals, collected = [], []
        leader_usage = SimpleNamespace(ru_maxrss=37, ru_utime=0, ru_stime=0)
        worker_usage = SimpleNamespace(ru_maxrss=81, ru_utime=0, ru_stime=0)
        work = self.work / (pin + "-" + survivor)
        work.mkdir()

        def advance(delay):
            clock[0] += delay
            self.assertLess(clock[0], 112, "unbounded retirement")

        def observe(kind, target, options):
            self.assertEqual((kind, options), (os.P_PID, os.WEXITED | os.WNOWAIT | os.WNOHANG))
            if target == pid and reserved:
                return SimpleNamespace(si_pid=pid, si_status=0, si_code=os.CLD_EXITED)
            if target == worker and member and survivor in ("adopted", "missed by first census"):
                return SimpleNamespace(si_pid=worker, si_status=signal.SIGTERM, si_code=os.CLD_KILLED) if dying else None
            raise ChildProcessError()

        def wait(target, options):
            nonlocal reserved, member
            self.assertEqual(options, os.WNOHANG)
            if reserved and target in (pid, -pid):
                collected.append((pid, member))
                reserved = False
                return pid, 0, leader_usage
            if target in (worker, -pid) and member and survivor in ("adopted", "missed by first census"):
                if not dying:
                    return 0, 0, None
                collected.append((worker, reserved))
                member = False
                return worker, signal.SIGTERM, worker_usage
            raise ChildProcessError()

        def send(group, sig):
            nonlocal member, dying
            self.assertEqual(group, pid)
            self.assertTrue(reserved, "numeric group used after the leader was consumed")
            if sig:
                signals.append(sig)
                dying = True
                if survivor == "exits on signal":
                    member = False

        def probe_pin(fd, sig, info=None, flags=0):
            self.assertEqual(flags, self.api._PIDFD_SIGNAL_PROCESS_GROUP)
            raise OSError(self.api.errno.EINVAL, "kernel supports only the leader")

        def fileno():
            if survivor == "late census":
                raise self.api._Failure("deadline_exceeded")
            return 7

        def census(_):
            if survivor == "late census":
                clock[0] = 106
            visible = member and (survivor != "missed by first census" or dying)
            return 0, 0, ([pid] if reserved else []) + ([worker] if visible else [])

        stream = SimpleNamespace(fileno=fileno, close=lambda: None)
        proc = SimpleNamespace(pid=pid, stdout=stream, stderr=stream)
        with ExitStack() as mocks:
            mocks.enter_context(patch.object(self.api, "_launch_native", return_value=proc))
            selector = mocks.enter_context(patch.object(self.api.selectors, "DefaultSelector"))
            selector.return_value.__enter__.return_value.select.side_effect = lambda timeout: advance(timeout) or []
            selector.return_value.__enter__.return_value.get_map.return_value = {}
            mocks.enter_context(patch.object(os, "set_blocking"))
            mocks.enter_context(patch.object(os, "pidfd_open", side_effect=OSError(24, "no pin")
                if pin == "missing" else lambda _: os.open(os.devnull, os.O_RDONLY)))
            mocks.enter_context(patch.object(signal, "pidfd_send_signal", side_effect=probe_pin))
            mocks.enter_context(patch.object(os, "waitid", side_effect=observe))
            mocks.enter_context(patch.object(os, "wait4", side_effect=wait))
            mocks.enter_context(patch.object(os, "getpgid", return_value=pid))
            mocks.enter_context(patch.object(self.api, "_signal_group", side_effect=send))
            mocks.enter_context(patch.object(self.api, "_group_usage", side_effect=census))
            mocks.enter_context(patch.object(self.api, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=advance)))
            args = dict(cwd=work, deadline=110, limits=self.small_limits(wall=5),
                        stdout_path=work/"out", stderr_path=work/"err")
            if survivor == "none":
                self.run_mocked_native([sys.executable, "-c", "pass"], **args)
            else:
                with self.assertRaises(self.api._Failure) as caught:
                    self.run_mocked_native([sys.executable, "-c", "pass"], **args)
                self.assertEqual(caught.exception.code,
                                 "deadline_exceeded" if survivor == "late census" else "native_execution_failed")
        receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
        self.assertEqual(receipt["status"], "PASS" if survivor == "none" else "FAIL")
        if survivor == "late census":
            self.assertEqual(collected, [])
            self.assertEqual(signals, [signal.SIGKILL])
            self.assertIsNone(receipt["exit_code"])
            self.assertEqual(receipt["cleanup_failure"]["unreaped_leader_pid"], pid)
            return
        self.assertEqual((receipt["exit_code"], receipt["final_maxrss_bytes"]), (0, 37 * 1024))
        self.assertIn(signal.SIGKILL, signals)
        adopted = survivor in ("adopted", "missed by first census")
        self.assertEqual(collected, ([(worker, True)] if adopted else []) + [(pid, False)])
        self.assertFalse(member)

    @_fixture_group_capable_pin()
    def test_untraced_wait_invalidates_cached_adopted_child_membership(self):
        importlib.import_module("queue")
        receipts = self.capture_command_receipts()
        leader, adopted = 42001, 42002
        usage = SimpleNamespace(ru_maxrss=0, ru_utime=0, ru_stime=0)
        for late in (True, False):
            with self.subTest(late=late):
                work = self.work / str(late)
                work.mkdir()
                now, waits, scans = 100, [], []
                initial = self.api._Failure('deadline_exceeded')
                def fail_setup():
                    raise initial
                stream = SimpleNamespace(fileno=fail_setup, close=lambda: None)
                proc = SimpleNamespace(pid=leader, stdout=stream, stderr=stream)
                def wait(target, flags):
                    nonlocal now
                    self.assertEqual(flags, os.WNOHANG)
                    waited = (adopted, leader)[len(waits)]
                    self.assertEqual(target, waited)
                    waits.append(waited)
                    if waited == adopted:
                        now = 105.1 if late else 101
                    return waited, signal.SIGKILL, usage
                def members(pid):
                    self.assertEqual(pid, leader)
                    self.assertLess(now, 105)
                    scans.append(now)
                    self.assertNotIn(leader, waits, "Numeric census after leader consumption")
                    return 0, 0, [leader] if waits else [leader, adopted]
                with patch.object(self.api, '_launch_native', return_value=proc), \
                     patch.object(self.api, '_signal_group'), patch.object(self.api, '_group_usage', side_effect=members), \
                     patch.object(self.api.os, 'wait4', side_effect=wait), \
                     patch.object(os, 'waitid', side_effect=lambda k,p,f: SimpleNamespace(si_pid=p)), \
                     patch.object(os, 'getpgid', return_value=leader), \
                     patch.object(self.api.time, 'monotonic', side_effect=lambda: now), patch.object(self.api.time, 'sleep'), \
                     self.assertRaises(self.api._Failure) as raised:
                    self.run_mocked_native([sys.executable, '-c', 'pass'], cwd=work, deadline=105,
                        limits=self.small_limits(), stdout_path=work/'out', stderr_path=work/'err')
                self.assertIs(raised.exception, initial)
                receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                self.assertEqual(receipt['exit_code'], None if late else -signal.SIGKILL)
                self.assertEqual(waits, [adopted] if late else [adopted, leader])
                self.assertEqual(scans, [100] if late else [100, 101, 101])
                if late:
                    failure = receipt['cleanup_failure']
                    self.assertFalse(failure['group_exit_verified'])
                    self.assertIsNone(failure['remaining_group_member_ids'])
                    self.assertIsNone(failure['remaining_group_members'])
                else:
                    self.assertNotIn('cleanup_failure', receipt)

    @_fixture_group_capable_pin()
    def test_group_cleanup_and_pipe_close_preserve_first_cancellation(self):
        importlib.import_module("queue")
        receipts = self.capture_command_receipts()
        for boundary in ("before_publication", "after_publication", "acquired_lock"):
            with self.subTest(reservation=boundary), ExitStack() as mocks:
                work = self.work / ("custody-" + boundary)
                work.mkdir()
                first = KeyboardInterrupt("reservation handoff")
                owners = []
                original_reserve = self.api._reserve_native_custody

                def reserve(owner):
                    owners.append(owner)
                    if boundary == "before_publication":
                        raise first
                    original_reserve(owner)
                    if boundary == "after_publication":
                        raise first

                mocks.enter_context(patch.object(self.api, "_reserve_native_custody", side_effect=reserve))
                mocks.enter_context(patch.object(self.api, "_launch_native",
                    side_effect=AssertionError("Reservation cancellation must precede native launch")))
                stores_before = self.api._store_command_receipt.call_count
                with self.mocked_native_custody() as case, ExitStack() as handoff:
                    lock = self.api._NATIVE_CUSTODY_LOCK
                    releases = []
                    if boundary == "acquired_lock":
                        self.assertIs(threading.current_thread(), threading.main_thread())

                        handler_errors = [ValueError("reservation handoff ordinary failure"), first]

                        def previous_handler(signum, frame):
                            raise handler_errors.pop(0)

                        handlers = [previous_handler]

                        def set_handler(signum, handler):
                            self.assertEqual(signum, signal.SIGINT)
                            previous, handlers[0] = handlers[0], handler
                            return previous

                        class AcquiredLock:
                            def acquire(_, *, blocking):
                                self.assertFalse(blocking)
                                acquired = lock.acquire(blocking=False)
                                if acquired:
                                    # Invoke only the constructed handler slot;
                                    # no process receives a real signal here.
                                    handlers[0](signal.SIGINT, None)
                                return acquired

                            def release(_):
                                releases.append("released")
                                lock.release()
                                handlers[0](signal.SIGINT, None)

                        handoff.enter_context(patch.object(self.api, "_NATIVE_CUSTODY_LOCK", new=AcquiredLock()))
                        handoff.enter_context(patch.object(signal, "getsignal", side_effect=lambda _: handlers[0]))
                        handoff.enter_context(patch.object(signal, "signal", side_effect=set_handler))
                    with self.assertRaises(KeyboardInterrupt) as caught:
                        self.api._run_native([sys.executable, "-c", "pass"], cwd=work,
                            deadline=time.monotonic() + 3, limits=self.small_limits(),
                            stdout_path=work/"out", stderr_path=work/"err")
                    self.assertIs(caught.exception, first)
                    self.assertEqual(len(owners), 1)
                    owner = owners[0]
                    self.assertFalse(owner.active)
                    self.assertTrue(owner.releasable())
                    self.assertIsNone(owner.birth_owner[0])
                    self.assertIsNone(owner.proc)
                    self.assertIsNone(owner.output)
                    self.assertEqual(case.outputs, [])
                    case.launcher.assert_not_called()
                    self.assertIs(case.slot[0], None if boundary == "before_publication" else owner)
                    self.assertTrue(lock.acquire(blocking=False), "Reservation must release its constructed lock")
                    lock.release()
                    if boundary == "acquired_lock":
                        self.assertEqual(releases, ["released"])
                        self.assertEqual(handler_errors, [])
                        self.assertIs(handlers[0], previous_handler)
                self.assertEqual(self.api._store_command_receipt.call_count,
                                 stores_before + (boundary != "before_publication"))

        class Guard:
            executable_fd, loader_fd = 71, 72

        for traced in (False, True):
            for initial in (self.api._Failure('deadline_exceeded'), SystemExit(1)):
                with self.subTest(initial=type(initial).__name__, traced=traced), ExitStack() as mocks:
                    signal_error = KeyboardInterrupt()
                    pipe_error = SystemExit(2)
                    closed = []
                    def fileno():
                        raise initial
                    def close_stdout():
                        closed.append("stdout")
                        raise pipe_error
                    child = SimpleNamespace(pid=42001,
                        stdout=SimpleNamespace(fileno=fileno, close=close_stdout),
                        stderr=SimpleNamespace(close=lambda: closed.append("stderr")))
                    usage = SimpleNamespace(ru_maxrss=0, ru_utime=0, ru_stime=0)
                    work = self.work / (type(initial).__name__+str(traced))
                    work.mkdir(mode=0o700)
                    guard = Guard() if traced else None
                    argv = ['/proc/self/fd/71'] if traced else [sys.executable, '-c', 'pass']
                    if traced:
                        trace = SimpleNamespace(leader=child.pid, leader_exit=None, leader_usage=None, tids={child.pid},
                                                start=lambda _: None, close=lambda: None, receipt=lambda: {})
                        def reap(end):
                            self.assertEqual(end, 105)
                            trace.leader_exit, trace.leader_usage = -signal.SIGKILL, usage
                            trace.tids.clear()
                        trace.kill_and_reap = reap
                        mocks.enter_context(patch.object(self.api, '_RuntimeGuard', Guard))
                        mocks.enter_context(patch.object(self.api, '_RuntimeTrace', return_value=trace))
                        mocks.enter_context(patch.object(self.api.fcntl, 'fcntl', return_value=255))
                    terminal = SimpleNamespace(si_pid=child.pid, si_code=os.CLD_KILLED, si_status=signal.SIGKILL)
                    with patch.object(self.api, "_launch_native", return_value=child), \
                         patch.object(self.api.time, 'monotonic', return_value=100), \
                         patch.object(self.api, "_signal_group", side_effect=[signal_error, None]) as group_signal, \
                         patch.object(self.api.os, 'waitid', return_value=terminal) as peek, \
                         patch.object(self.api.os, 'wait4', return_value=(child.pid, signal.SIGKILL, usage)) as wait, \
                         patch.object(self.api, '_group_usage', return_value=(0, 0, [child.pid])) as observe, \
                         self.assertRaises((KeyboardInterrupt, SystemExit)) as caught:
                        self.run_mocked_native(argv, cwd=work, deadline=105, limits=self.small_limits(),
                            stdout_path=work/"out", stderr_path=work/"err", runtime_guard=guard)
                    expected = initial if isinstance(initial, SystemExit) else signal_error
                    self.assertIs(caught.exception, expected)
                    self.assertEqual(closed, ["stdout", "stderr"])
                    receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                    self.assertEqual(receipt["status"], "FAIL")
                    self.assertEqual([c.args for c in group_signal.call_args_list], [(child.pid, signal.SIGKILL)]*2)
                    self.assertIsNone(receipt['cleanup_failure']['unreaped_leader_pid'])
                    self.assertEqual(receipt['exit_code'], -signal.SIGKILL)
                    if traced:
                        self.assertTrue(receipt['cleanup_failure']['reaping_verified'])
                        peek.assert_not_called()
                        wait.assert_not_called()
                    else:
                        peek.assert_called_once_with(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                        wait.assert_called_once_with(child.pid, os.WNOHANG)
                        observe.assert_called_once_with(child.pid)
                        self.assertTrue(receipt['cleanup_failure']['group_exit_verified'])
                    self.assertIn("_run_native.stdout_close: SystemExit", expected.__notes__)

        for body, faults, selected in (
                (self.api._Failure("executor_identity_mismatch"), {"err": OSError()}, "body"),
                (KeyboardInterrupt(), {"selector": SystemExit(), "out": OSError()}, "body"),
                (self.api._Failure("deadline_exceeded"), {"selector": OSError(), "err": SystemExit()}, "err"),
                (None, {"selector": OSError(), "err": KeyboardInterrupt(), "out": SystemExit()}, "err"),
                (None, {"out": OSError()}, "supervisor")):
            with self.subTest(output_scope=selected, body=type(body).__name__), ExitStack() as stack:
                self.counter += 1
                work = self.work / ("command-output-close-" + str(self.counter))
                work.mkdir()
                attempts = []
                delayed_close = selected == "err" and isinstance(body, self.api._Failure)
                close_entered, release_close = threading.Event(), threading.Event()
                stop_seen, completion_observed = [False], [False]
                real_open = Path.open
                real_selector = self.api.selectors.DefaultSelector

                @contextmanager
                def recording(role, context):
                    try:
                        with context as item:
                            yield item
                    finally:
                        attempts.append(role)
                        if role in faults:
                            raise faults[role]

                class OutputStream:
                    def __init__(stream, role, raw):
                        stream.role, stream.raw = role, raw

                    def __getattr__(stream, name):
                        return getattr(stream.raw, name)

                    def close(stream):
                        attempts.append(stream.role)
                        stream.raw.close()
                        if delayed_close and stream.role == "err":
                            close_entered.set()
                            self.assertTrue(release_close.wait(1), "Fixture close publication must be released")
                        if stream.role in faults:
                            raise faults[stream.role]

                def open_output(path, *args, **kwargs):
                    raw = real_open(path, *args, **kwargs)
                    return OutputStream(path.name, raw) if path in (work/"out", work/"err") else raw

                real_output_owner = self.api._NativeOutputOwner

                def completed_close_owner(*args, **kwargs):
                    output = real_output_owner(*args, **kwargs)
                    original_stop, original_done = output.stop, output.done.is_set

                    def observe_completion():
                        if delayed_close and stop_seen[0] and not completion_observed[0]:
                            completion_observed[0] = True
                            # Publish the actual close fault at this constructed
                            # completion observation, after any earlier poll.
                            release_close.set()
                            self.assertTrue(output.done.wait(1))
                            output.thread.join(timeout=1)
                            self.assertFalse(output.thread.is_alive())
                        return original_done()

                    def stop():
                        # Fixture-only ordering of nonblocking file closes.
                        # Production refusal neither waits nor cross-closes.
                        original_stop()
                        if delayed_close and not stop_seen[0]:
                            stop_seen[0] = True
                            self.assertTrue(close_entered.wait(1))
                            return
                        self.assertTrue(output.done.wait(1))
                        output.thread.join(timeout=1)
                        self.assertFalse(output.thread.is_alive())

                    output.stop = stop
                    output.done.is_set = observe_completion
                    return output

                stream = SimpleNamespace(fileno=lambda: -1, close=lambda: None)
                proc = SimpleNamespace(pid=42001, stdout=stream, stderr=stream)
                usage = SimpleNamespace(ru_maxrss=1, ru_utime=0.0, ru_stime=0.0)
                selector = real_selector()
                stack.callback(selector.close)
                stack.enter_context(patch.object(selector, "register"))
                stack.enter_context(patch.object(self.api.selectors, "DefaultSelector",
                                                 return_value=recording("selector", selector)))
                stack.enter_context(patch.object(Path, "open", new=open_output))
                stack.enter_context(patch.object(self.api, "_NativeOutputOwner", side_effect=completed_close_owner))
                stack.enter_context(patch.object(self.api, "_launch_native", return_value=proc,
                                                 side_effect=body))
                stack.enter_context(patch.object(os, "pidfd_open", side_effect=ProcessLookupError))
                stack.enter_context(patch.object(os, "set_blocking"))
                stack.enter_context(patch.object(os, "waitid", return_value=SimpleNamespace(
                    si_pid=proc.pid, si_code=os.CLD_EXITED, si_status=0)))
                stack.enter_context(patch.object(self.api, "_group_usage", return_value=(0, 0, [proc.pid])))
                stack.enter_context(patch.object(self.api, "_signal_group"))
                stack.enter_context(patch.object(os, "wait4", return_value=(proc.pid, 0, usage)))
                with self.assertRaises((self.api._Failure, KeyboardInterrupt, SystemExit)) as caught:
                    self.run_mocked_native([sys.executable, "-c", "pass"], cwd=work, deadline=time.monotonic()+3,
                                         limits=self.small_limits(), stdout_path=work/"out", stderr_path=work/"err")
                expected = (body if isinstance(body, (KeyboardInterrupt, SystemExit)) else
                            next((faults[role] for role in attempts
                                  if isinstance(faults.get(role), (KeyboardInterrupt, SystemExit))), body))
                if expected is not None:
                    self.assertIs(caught.exception, expected)
                else:
                    self.assertIsInstance(caught.exception, self.api._Failure)
                if body is not None and expected is not body:
                    self.assertIs(caught.exception.__cause__ or caught.exception.__context__, body)
                self.assertCountEqual(attempts, ["selector", "err", "out"])
                self.assertEqual(len(attempts), 3)
                if delayed_close:
                    self.assertTrue(stop_seen[0])
                    self.assertTrue(completion_observed[0])
                    self.assertTrue(release_close.is_set())
                receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                self.assertEqual(receipt["status"], "FAIL")
                self.assertEqual(receipt["diagnostic"], body.code if isinstance(body, self.api._Failure)
                                 else "native_execution_failed")

        with self.subTest(cleanup_deadline='expired'):
            work = self.work / 'expired-cleanup'
            work.mkdir(mode=0o700)
            clock = [100]
            cancellation = KeyboardInterrupt()
            def fail_setup():
                raise self.api._Failure('deadline_exceeded')
            def interrupted_signal(pid, signum):
                clock[0] = 105
                raise cancellation
            stream = SimpleNamespace(fileno=fail_setup, close=lambda: None)
            child = SimpleNamespace(pid=42001, stdout=stream, stderr=stream)
            with patch.object(self.api, '_launch_native', return_value=child), \
                 patch.object(self.api.time, 'monotonic', side_effect=lambda: clock[0]), \
                 patch.object(self.api, '_signal_group', side_effect=interrupted_signal) as group_signal, \
                 patch.object(self.api.os, 'waitid', return_value=None) as peek, \
                 patch.object(self.api.os, 'wait4') as wait, \
                 patch.object(self.api, '_group_usage', return_value=(0, 0, [child.pid])), \
                 self.mocked_native_custody() as case:
                with self.assertRaises(KeyboardInterrupt) as caught:
                    self.api._run_native([sys.executable, '-c', 'pass'], cwd=work, deadline=105,
                        limits=self.small_limits(), stdout_path=work/'out', stderr_path=work/'err')
                # Keep this unproved owner visible to a second call in the
                # same context. Independent constructed cases alone isolate it.
                retained = case.slot[0]
                self.assertFalse(retained.retirement_verified)
                receipt_path = work / "out.receipt.json"
                first_observation = receipts[receipt_path]
                first_receipt_bytes = canonical(first_observation.receipt)
                first_saved_bytes = receipt_path.read_bytes() if receipt_path.exists() else None
                stores_before = self.api._store_command_receipt.call_count
                with self.assertRaises(self.api._Failure) as refused:
                    self.api._run_native([sys.executable, '-c', 'pass'], cwd=work, deadline=130,
                        limits=self.small_limits(), stdout_path=work/'out', stderr_path=work/'err')
                self.assertEqual(refused.exception.code, 'resource_unavailable')
                self.assertIs(case.slot[0], retained)
                self.assertEqual(self.api._store_command_receipt.call_count, stores_before)
                self.assertIs(receipts[receipt_path], first_observation)
                self.assertEqual(canonical(first_observation.receipt), first_receipt_bytes)
                self.assertEqual(receipt_path.read_bytes() if receipt_path.exists() else None, first_saved_bytes)
                case.launcher.assert_called_once()
                self.assertEqual(len(case.outputs), 1)
            self.assertIs(caught.exception, cancellation)
            group_signal.assert_called_once_with(child.pid, signal.SIGKILL)
            peek.assert_called_once_with(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            wait.assert_not_called()
            failure = self.command_receipt_evidence(work / "out.receipt.json", receipts)['cleanup_failure']
            self.assertEqual(failure['unreaped_leader_pid'], child.pid)
            self.assertFalse(failure['group_exit_verified'])
            self.assertEqual(failure['remaining_group_member_ids'], [child.pid])
            self.assertEqual([row['stage'] for row in failure['errors']], ['signal_group', 'leader_wait', 'group_wait'])

    def test_trace_close_cancellation_wins_over_ordinary_pipe_failure(self):
        importlib.import_module("queue")
        class Guard:
            executable_fd, loader_fd=71,72
        class Stream:
            def __init__(self,error=None): self.error=error
            def fileno(self): return -1
            def close(self):
                if self.error is not None: raise self.error
        class Selector:
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def register(self,*args): pass
            def select(self,**kwargs): return ()
            def get_map(self): return {}
        for cancellation in (KeyboardInterrupt(),SystemExit(7)):
            with self.subTest(cancellation=type(cancellation).__name__), tempfile.TemporaryDirectory() as d:
                work=Path(d).resolve()
                def close_trace(): raise cancellation
                trace=SimpleNamespace(start=lambda _:None,drain=lambda:0,leader_exit=0,
                    leader_usage=SimpleNamespace(ru_maxrss=0,ru_utime=0,ru_stime=0),
                    tids=set(),finish=lambda:None,receipt=lambda:{},close=close_trace)
                child=SimpleNamespace(pid=123,stdout=Stream(OSError('pipe close')),stderr=Stream())
                with patch.object(self.api,'_RuntimeGuard',Guard), \
                     patch.object(self.api,'_RuntimeTrace',return_value=trace), \
                     patch.object(os, "pidfd_open", side_effect=ProcessLookupError), \
                     patch.object(self.api.fcntl,'fcntl',return_value=255), \
                     patch.object(self.api.os,'set_blocking'), \
                     patch.object(self.api,'_launch_native',return_value=child), \
                     patch.object(self.api.selectors,'DefaultSelector',return_value=Selector()), \
                     patch.object(self.api,'_group_usage',return_value=(0,0,[])):
                    with self.assertRaises(type(cancellation)) as caught:
                        self.run_mocked_native(['/proc/self/fd/71'],cwd=work,deadline=time.monotonic()+5,
                            limits=self.small_limits(),stdout_path=work/'out',stderr_path=work/'err',
                            runtime_guard=Guard())
                self.assertIs(caught.exception,cancellation)
                receipt=json.loads((work/'out.receipt.json').read_bytes())
                self.assertEqual(receipt['status'],'FAIL')
                self.assertEqual([row['stage'] for row in receipt['cleanup_failure']['errors']],
                                 ['stdout_close','trace_close'])

    def small_limits(self, *, rss=256 * 1024**2, wall=5):
        return self.api._CommandLimits(
            address_space_bytes=512 * 1024**2, rss_bytes=rss, wall_seconds=wall,
            stdout_bytes=1024**2, stderr_bytes=1024**2, file_bytes=1024**2,
            disk_bytes=8 * 1024**2, free_disk_bytes=1024**2,
        )

    def run_small(self, code, limits):
        return self.api._run_native(
            [sys.executable, "-I", "-B", "-c", code], cwd=self.work,
            deadline=time.monotonic() + 10, limits=limits,
            stdout_path=self.work / "child.stdout", stderr_path=self.work / "child.stderr",
        )

    def test_t01_intake_positive_and_opt_in_entry(self):

        # A stream-construction failure may already have closed its raw FD.
        # Fault both standard factory seams; never infer ownership from a number.
        import builtins
        reader_path = self.work / "owned-read-setup.txt"
        reader_path.write_bytes(b"owned reader bytes\n")
        real_open, real_fstat = os.open, os.fstat
        real_fdopen, real_close = os.fdopen, os.close
        real_stream_open = builtins.open
        factory_error = MemoryError("Constructed buffered-reader allocation failure")
        captured, factory_streams, raw_recloses, owned = [], [], [], set()

        def capture_reader_open(path, *args, **kwargs):
            fd = real_open(path, *args, **kwargs)
            if Path(path) == reader_path:
                captured.append(fd)
                owned.add(fd)
            return fd

        def transferred_factory_failure(file, mode="r", *args, **kwargs):
            if isinstance(file, int):
                fd = file
            elif Path(file) == reader_path:
                fd = kwargs["opener"](file, os.O_RDONLY)
            else:
                return real_stream_open(file, mode, *args, **kwargs)
            raw = real_fdopen(fd, "rb", buffering=0)
            factory_streams.append(raw)
            raw.close()
            owned.discard(fd)
            raise factory_error

        def record_raw_reclose(fd):
            if fd in captured:
                raw_recloses.append(fd)
            return real_close(fd)

        try:
            with patch.object(self.api.os, "open", side_effect=capture_reader_open), \
                    patch.object(builtins, "open", side_effect=transferred_factory_failure), \
                    patch.object(self.api.os, "fdopen", side_effect=transferred_factory_failure), \
                    patch.object(self.api.os, "close", side_effect=record_raw_reclose):
                with self.assertRaises(MemoryError) as caught:
                    self.api._open_read(reader_path, 128, "resource_unavailable")
            self.assertIs(caught.exception, factory_error)
            self.assertEqual(len(captured), 1)
            self.assertEqual(len(factory_streams), 1)
            self.assertTrue(factory_streams[0].closed)
            self.assertEqual(raw_recloses, [])
            self.assertEqual(owned, set())
            with self.assertRaises(OSError):
                real_fstat(captured[0])
        finally:
            for fd in tuple(owned):
                real_close(fd)
                owned.remove(fd)

        # Once a stream exists, failed validation closes that stream once.
        # Cleanup cannot replace the local failure or cancellation.
        for initiating, close_fault in (
                (self.api._Failure("deadline_exceeded"), True),
                (KeyboardInterrupt(), True), (SystemExit(9), True),
                (OSError(5, "Constructed reader validation failure"), False)):
            with self.subTest(owned_reader_validation=type(initiating).__name__):
                captured, streams, close_attempts, owned = [], [], [], set()
                secondary = OSError(5, "Constructed stream cleanup failure")

                class OwnedReader:
                    def __init__(stream, raw):
                        stream.raw = raw

                    def __getattr__(stream, name):
                        return getattr(stream.raw, name)

                    def close(stream):
                        fd = stream.raw.fileno()
                        close_attempts.append(fd)
                        stream.raw.close()
                        owned.discard(fd)
                        if close_fault:
                            raise secondary

                def capture_open(path, *args, **kwargs):
                    fd = real_open(path, *args, **kwargs)
                    if Path(path) == reader_path:
                        captured.append(fd)
                        owned.add(fd)
                    return fd

                def checked_factory(file, mode="r", *args, **kwargs):
                    raw = (real_fdopen(file, mode, *args, **kwargs) if isinstance(file, int)
                           else real_stream_open(file, mode, *args, **kwargs))
                    if isinstance(file, int) or Path(file) == reader_path:
                        streams.append(raw)
                        return OwnedReader(raw)
                    return raw

                def validation_fstat(fd):
                    if fd in owned:
                        raise initiating
                    return real_fstat(fd)

                try:
                    with patch.object(self.api.os, "open", side_effect=capture_open), \
                            patch.object(builtins, "open", side_effect=checked_factory), \
                            patch.object(self.api.os, "fdopen", side_effect=checked_factory), \
                            patch.object(self.api.os, "fstat", side_effect=validation_fstat):
                        expected = self.api._Failure if isinstance(initiating, OSError) else type(initiating)
                        with self.assertRaises(expected) as caught:
                            self.api._open_read(reader_path, 128, "resource_unavailable")
                    if isinstance(initiating, OSError):
                        self.assertEqual(caught.exception.code, "resource_unavailable")
                    else:
                        self.assertIs(caught.exception, initiating)
                    self.assertEqual(len(streams), 1)
                    self.assertEqual(close_attempts, captured)
                    self.assertTrue(streams[0].closed)
                    self.assertEqual(owned, set())
                finally:
                    for raw in streams:
                        if not raw.closed:
                            fd = raw.fileno()
                            raw.close()
                            owned.discard(fd)
                    for fd in tuple(owned):
                        real_close(fd)
                        owned.remove(fd)

        with self.api._open_read(reader_path, 128, "resource_unavailable") as opened_reader:
            self.assertEqual(opened_reader.read(), b"owned reader bytes\n")
            reader_fd = opened_reader.fileno()
            real_fstat(reader_fd)
        with self.assertRaises(OSError):
            real_fstat(reader_fd)

        # A writer factory can fail before taking a descriptor. No unowned raw
        # FD may leak; fallback runs only after the product evidence assertions.
        writer_path = self.work / "owned-json-factory.json"
        writer_error = MemoryError("Constructed writer factory failure")
        writer_fds, writer_owned, writer_calls = [], set(), []

        def capture_writer_open(path, *args, **kwargs):
            fd = real_open(path, *args, **kwargs)
            if Path(path) == writer_path:
                writer_fds.append(fd)
                writer_owned.add(fd)
            return fd

        def fail_writer_factory(file, mode="r", *args, **kwargs):
            if isinstance(file, int) or Path(file) == writer_path:
                writer_calls.append(mode)
                raise writer_error
            return real_stream_open(file, mode, *args, **kwargs)

        try:
            with patch.object(self.api.os, "open", side_effect=capture_writer_open), \
                    patch.object(builtins, "open", side_effect=fail_writer_factory), \
                    patch.object(self.api.os, "fdopen", side_effect=fail_writer_factory):
                with self.assertRaises(MemoryError) as caught:
                    self.api._private_json(writer_path, {"status": "constructed"})
            self.assertIs(caught.exception, writer_error)
            self.assertEqual(writer_calls, ["wb"])
            for fd in writer_fds:
                with self.assertRaises(OSError):
                    real_fstat(fd)
                writer_owned.discard(fd)
            self.assertEqual(writer_owned, set())
        finally:
            for fd in tuple(writer_owned):
                real_close(fd)
                writer_owned.remove(fd)

        self.assertTrue(callable(self.api.align_paired_fastq))
        self.assertEqual(tuple(inspect.signature(self.api.align_paired_fastq).parameters),
                         ("r1", "r2", "input_profile", "execution_profile", "resources", "timeout_seconds"))
        self.assertEqual(tuple(field.name for field in fields(self.api.AlignmentResources)),
                         ("reference_fasta", "reference_fai", "reference_dictionary", "bwa_index_prefix",
                          "bwa_executable", "samtools_executable", "private_work_root"))
        self.assertTrue(self.api.AlignmentResources.__dataclass_params__.frozen)
        r1, r2 = fixture_pair()
        manifest = json.loads((FIXTURES / "fixture-manifest.json").read_text())
        for expected in manifest["files"]:
            value = (FIXTURES / expected["path"]).read_bytes()
            self.assertEqual((len(value), digest(value)), (expected["bytes"], expected["sha256"]))
        self.assertEqual(digest(synthetic_reference()), manifest["reference"]["sha256"])
        input_profile = json.loads((FIXTURES / "input-profile.json").read_text())
        snapshot = self.snapshot(r1, r2, profile=input_profile)
        self.assertEqual(snapshot.pair_count, 128)
        self.assertEqual(snapshot.expected_reads, Counter(fastq_records(r1, 1) + fastq_records(r2, 2)))
        self.assertEqual(snapshot.input_profile_sha256, digest(canonical(input_profile)))
        self.api._verify_snapshot(snapshot, time.monotonic() + 10)
        profile = json.loads((ROOT / "resources/alignment-profiles/paired-fastq-grch38-p14-bwa-mem2-v1.json").read_text())
        self.assertIs(profile["default_enabled"], False)
        selected_execution = execution_profile()
        integer_execution = dict(selected_execution, deterministic=1)
        with patch.object(self.api, "_workspace",
                          side_effect=AssertionError("Rejected profile must not create a workspace")) as workspace:
            refused = self.api.align_paired_fastq(
                r1, r2, input_profile, execution_profile=integer_execution,
                resources=self.unused_resources())
        workspace.assert_not_called()
        self.assertFalse(refused.is_valid)
        self.assertEqual(refused.artifacts, ())
        self.assertEqual(refused.to_dict()["canonical_payload"]["diagnostics"],
                         [{"code": "unsupported_execution_profile"}])
        reordered_execution = dict(reversed(tuple(selected_execution.items())))
        with patch.object(self.api, "_snapshot_inputs",
                          side_effect=self.api._Failure("input_intake_refused")) as intake:
            reached_intake = self.api.align_paired_fastq(
                r1, r2, input_profile, execution_profile=reordered_execution,
                resources=self.unused_resources())
        intake.assert_called_once()
        self.assertFalse(reached_intake.is_valid)
        self.assertEqual(reached_intake.to_dict()["canonical_payload"]["diagnostics"],
                         [{"code": "input_intake_refused"}])

        # A missing schema validator is a resource refusal before any intake,
        # workspace allocation, resource discovery or native command.
        import builtins
        original_import = builtins.__import__

        def missing_validator(name, *args, **kwargs):
            if name == "jsonschema" or name.startswith("jsonschema."):
                raise ModuleNotFoundError("Constructed unavailable validator", name="jsonschema")
            return original_import(name, *args, **kwargs)

        with patch.object(builtins, "__import__", side_effect=missing_validator), \
                patch.object(self.api, "_capture_input_profile",
                             side_effect=AssertionError("Missing validator must precede intake")) as capture, \
                patch.object(self.api, "_workspace",
                             side_effect=AssertionError("Missing validator must not create a workspace")) as workspace, \
                patch.object(self.api, "_observe_resources",
                             side_effect=AssertionError("Missing validator must not inspect executors")) as observation, \
                patch.object(self.api, "_run_native",
                             side_effect=AssertionError("Missing validator must not execute")) as native:
            self.failure("resource_unavailable",
                         lambda: self.api._validate_export(self.api._payload(code="deadline_exceeded")))
            direct_refusal = self.api._refusal("deadline_exceeded")
            unavailable = self.api.align_paired_fastq(
                r1, r2, input_profile, execution_profile=selected_execution,
                resources=self.unused_resources())
        for refusal in (direct_refusal, unavailable):
            self.assertFalse(refusal.is_valid)
            self.assertEqual(refusal.artifacts, ())
            self.assertEqual(refusal.to_dict()["canonical_payload"]["diagnostics"],
                             [{"code": "resource_unavailable"}])
        capture.assert_not_called()
        workspace.assert_not_called()
        observation.assert_not_called()
        native.assert_not_called()


        # An installed validator with the wrong distribution version is also a
        # resource refusal, before any input capture or owned workspace.
        from importlib import metadata
        original_version = metadata.version

        def wrong_validator_version(name):
            return "4.25.1" if name == "jsonschema" else original_version(name)

        with patch.object(metadata, "version", side_effect=wrong_validator_version), \
                patch.object(self.api, "_capture_input_profile",
                             side_effect=AssertionError("Wrong validator must precede intake")) as capture, \
                patch.object(self.api, "_workspace",
                             side_effect=AssertionError("Wrong validator must not create a workspace")) as workspace, \
                patch.object(self.api, "_observe_resources",
                             side_effect=AssertionError("Wrong validator must not inspect executors")) as observation, \
                patch.object(self.api, "_run_native",
                             side_effect=AssertionError("Wrong validator must not execute")) as native:
            self.failure("resource_unavailable",
                         lambda: self.api._validate_export(self.api._payload(code="deadline_exceeded")))
            wrong_version_refusal = self.api._refusal("deadline_exceeded")
            wrong_version = self.api.align_paired_fastq(
                r1, r2, input_profile, execution_profile=selected_execution,
                resources=self.unused_resources())
        for refusal in (wrong_version_refusal, wrong_version):
            self.assertFalse(refusal.is_valid)
            self.assertEqual(refusal.artifacts, ())
            self.assertEqual(refusal.to_dict()["canonical_payload"]["diagnostics"],
                             [{"code": "resource_unavailable"}])
        capture.assert_not_called()
        workspace.assert_not_called()
        observation.assert_not_called()
        native.assert_not_called()

        # Repeated references must be refused without constructing their full
        # escaped representation. The bounded vector is about 6 MiB under the
        # obsolete eager encoder; it does not allocate the large audit payload.
        amplified = ["\0" * 1024] * 1024
        caller_tracing = tracemalloc.is_tracing()
        trace_sentinel = bytearray(32)
        caller_trace = tracemalloc.get_object_traceback(trace_sentinel) if caller_tracing else None
        caller_peak = tracemalloc.get_traced_memory()[1] if caller_tracing else None
        caller_limit = tracemalloc.get_traceback_limit() if caller_tracing else None
        allocation_code = r"""
import importlib
import json
import sys
import tracemalloc
sys.path.insert(0, sys.argv[1])
api = importlib.import_module("omnigenis.capabilities.paired_read_alignment")
amplified = ["\0" * 1024] * 1024
tracemalloc.stop()
tracemalloc.start()
diagnostic = None
try:
    api._capture_json(amplified, 4096, "unsupported_execution_profile")
except api._Failure as error:
    diagnostic = error.code
finally:
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
print(json.dumps({"diagnostic": diagnostic, "peak": peak}, sort_keys=True))
"""
        allocation_run = self.api.subprocess.run(
            [sys.executable, "-I", "-B", "-c", allocation_code, str(ROOT)],
            capture_output=True, text=True, timeout=10, check=False)
        self.assertEqual(allocation_run.returncode, 0, allocation_run.stderr)
        allocation = json.loads(allocation_run.stdout)
        self.assertEqual(set(allocation), {"diagnostic", "peak"})
        self.assertEqual(allocation["diagnostic"], "unsupported_execution_profile")
        self.assertIs(type(allocation["peak"]), int)
        self.assertLess(allocation["peak"], 1024 * 1024)
        self.assertEqual(tracemalloc.is_tracing(), caller_tracing)
        if caller_tracing:
            self.assertEqual(tracemalloc.get_object_traceback(trace_sentinel), caller_trace)
            self.assertEqual(tracemalloc.get_traceback_limit(), caller_limit)
            self.assertGreaterEqual(tracemalloc.get_traced_memory()[1], caller_peak)
        for value in ({"z": "\0\\\"\U0001f642", "a": [None, True, False, -(2**63), 2**64 - 1]},
                      {"empty": []}, ["abc", "def"]):
            encoded = canonical(value)
            self.assertEqual(self.api._capture_json(value, len(encoded), "invalid_input_profile"), encoded)
            self.failure("invalid_input_profile",
                         lambda value=value, cap=len(encoded)-1:
                         self.api._capture_json(value, cap, "invalid_input_profile"))
        for is_execution, expected in ((True, "unsupported_execution_profile"), (False, "invalid_input_profile")):
            with self.subTest(amplified_execution=is_execution), \
                    patch.object(self.api, "_workspace",
                                 side_effect=AssertionError("Oversized profile must not create a workspace")), \
                    patch.object(self.api, "_run_native",
                                 side_effect=AssertionError("Oversized profile must not execute")):
                refused = self.api.align_paired_fastq(
                    r1, r2, input_profile if is_execution else amplified,
                    execution_profile=amplified if is_execution else execution_profile(),
                    resources=self.unused_resources())
            self.assertFalse(refused.is_valid)
            self.assertEqual(refused.artifacts, ())
            self.assertEqual(refused.to_dict()["canonical_payload"]["diagnostics"], [{"code": expected}])

        invalid_declarations = []
        missing_run = copy.deepcopy(input_profile)
        missing_run.pop("declared_run")
        invalid_declarations.append(missing_run)
        incomplete_run = copy.deepcopy(input_profile)
        incomplete_run["declared_run"] = {}
        invalid_declarations.append(incomplete_run)
        duplicate_input = copy.deepcopy(input_profile)
        duplicate_input["r2"]["input_id"] = duplicate_input["r1"]["input_id"]
        invalid_declarations.append(duplicate_input)
        for declaration in invalid_declarations:
            with self.subTest(declaration=declaration), \
                    patch.object(self.api, "_workspace",
                                 side_effect=self.api._Failure("resource_unavailable")) as workspace, \
                    patch.object(self.api, "_run_native",
                                 side_effect=AssertionError("Invalid declaration must not execute")):
                refused = self.api.align_paired_fastq(
                    r1, r2, declaration, execution_profile=execution_profile(),
                    resources=self.unused_resources())
                self.assertFalse(refused.is_valid)
                self.assertEqual(refused.artifacts, ())
                self.assertEqual(refused.to_dict()["canonical_payload"]["diagnostics"],
                                 [{"code": "invalid_input_profile"}])
                workspace.assert_not_called()


        # Snapshot storage failures retain their fixed resource diagnostic.
        original_tee = self.api._Tee
        for seam in ("file_write", "memfd_write"):
            captured = []

            def denied_write(*args):
                raise OSError(28, "Constructed snapshot storage failure")

            def capture_tee(data, output, descriptor, deadline):
                if seam == "file_write":
                    output = SimpleNamespace(write=denied_write)
                stream = original_tee(data, output, descriptor, deadline)
                captured.append(stream)
                return stream

            with self.subTest(snapshot_storage=seam), ExitStack() as stack:
                stack.enter_context(patch.object(self.api, "_Tee", side_effect=capture_tee))
                if seam == "memfd_write":
                    stack.enter_context(patch.object(self.api.os, "write", side_effect=denied_write))
                observation = stack.enter_context(patch.object(
                    self.api, "_observe_resources",
                    side_effect=AssertionError("Failed snapshot must not inspect executors")))
                native = stack.enter_context(patch.object(
                    self.api, "_run_native",
                    side_effect=AssertionError("Failed snapshot must not execute")))
                refused = self.api.align_paired_fastq(
                    r1, r2, input_profile, execution_profile=execution_profile(),
                    resources=self.unused_resources())
                self.assertFalse(refused.is_valid)
                self.assertEqual(refused.artifacts, ())
                self.assertEqual(refused.to_dict()["canonical_payload"]["diagnostics"],
                                 [{"code": "resource_unavailable"}])
                self.assertTrue(captured)
                failures = [stream.failure for stream in captured if stream.failure is not None]
                self.assertTrue(failures)
                self.assertTrue(all(isinstance(error, self.api._Failure)
                                    and error.code == "resource_unavailable" for error in failures))
                observation.assert_not_called()
                native.assert_not_called()

        # Errors can also occur after valid intake when the buffered mates are finalized.
        real_open = Path.open
        real_fsync = os.fsync
        for operation in ("flush", "fsync"):
            for mate_name in ("input-r1.fastq", "input-r2.fastq"):
                with self.subTest(snapshot_finalization=operation, target=mate_name):
                    writers, active_fds, closed, faults = [], {}, [], []

                    created_memfds, closed_memfds, owned_memfds = [], [], {}
                    real_create, real_close = os.memfd_create, os.close

                    def create_memfd(name, flags):
                        fd = real_create(name, flags)
                        if name in ("alignment-input-r1", "alignment-input-r2"):
                            identity = os.fstat(fd)
                            owned_memfds[fd] = (identity.st_dev, identity.st_ino)
                            created_memfds.append((name, fd))
                        return fd

                    def close_memfd(fd):
                        if fd in owned_memfds:
                            identity = os.fstat(fd)
                            self.assertEqual((identity.st_dev, identity.st_ino), owned_memfds[fd])
                            del owned_memfds[fd]  # An ambiguous close must not be retried.
                            closed_memfds.append(fd)
                        return real_close(fd)

                    class SnapshotWriter:
                        def __init__(stream, path, underlying):
                            stream.path = path
                            stream.underlying = underlying
                            active_fds[underlying.fileno()] = stream

                        def __getattr__(stream, name):
                            return getattr(stream.underlying, name)

                        def flush(stream):
                            if operation == "flush" and stream.path.name == mate_name:
                                faults.append((operation, mate_name))
                                raise OSError(28, "Constructed buffered snapshot failure")
                            return stream.underlying.flush()

                        def close(stream):
                            closed.append(stream.path.name)
                            active_fds.pop(stream.underlying.fileno())
                            return stream.underlying.close()

                    def open_snapshot(path, *args, **kwargs):
                        underlying = real_open(path, *args, **kwargs)
                        if args == ("xb",) and path.name in ("input-r1.fastq", "input-r2.fastq"):
                            writers.append(underlying)
                            return SnapshotWriter(path, underlying)
                        return underlying

                    def sync_snapshot(fd):
                        stream = active_fds.get(fd)
                        if operation == "fsync" and stream is not None and stream.path.name == mate_name:
                            faults.append((operation, mate_name))
                            raise OSError(28, "Constructed durable snapshot failure")
                        return real_fsync(fd)

                    try:
                        with ExitStack() as stack:
                            stack.enter_context(patch.object(Path, "open", new=open_snapshot))
                            stack.enter_context(patch.object(self.api.os, "memfd_create", side_effect=create_memfd))
                            stack.enter_context(patch.object(self.api.os, "close", side_effect=close_memfd))
                            stack.enter_context(patch.object(self.api.os, "fsync", side_effect=sync_snapshot))
                            observe = stack.enter_context(patch.object(
                                self.api, "_observe_resources", side_effect=AssertionError("Invalid snapshot admission")))
                            refused = self.api.align_paired_fastq(
                                r1, r2, input_profile, execution_profile=execution_profile(),
                                resources=self.unused_resources())
                        self.assertFalse(refused.is_valid)
                        self.assertEqual(refused.artifacts, ())
                        self.assertEqual(faults, [(operation, mate_name)])
                        self.assertCountEqual(closed, ["input-r1.fastq", "input-r2.fastq"])
                        self.assertTrue(all(stream.closed for stream in writers))
                        self.assertFalse(active_fds)
                        self.assertEqual([name for name, _ in created_memfds],
                                         ["alignment-input-r1", "alignment-input-r2"])
                        self.assertCountEqual(closed_memfds, [fd for _, fd in created_memfds])
                        self.assertFalse(owned_memfds, "A failed finalization retained its snapshot memfd")
                        observe.assert_not_called()
                        self.assertEqual(refused.to_dict()["canonical_payload"]["diagnostics"],
                                         [{"code": "resource_unavailable"}])
                    finally:
                        for fd, expected_id in owned_memfds.items():
                            try:
                                current = os.fstat(fd)
                            except OSError as error:
                                if error.errno != 9:
                                    raise
                            else:
                                if (current.st_dev, current.st_ino) == expected_id:
                                    real_close(fd)
                        for stream in writers:
                            if not stream.closed:
                                stream.close()

        # Source-read errors are distinct from snapshot storage errors.
        source_error = OSError(5, "Constructed source read failure")
        source_tee = original_tee(b"record", io.BytesIO(), -1, time.monotonic() + 10)
        with patch.object(source_tee, "source", SimpleNamespace(
                read=lambda count: (_ for _ in ()).throw(source_error))):
            with self.assertRaises(OSError) as caught:
                source_tee.read(1)
        self.assertIs(caught.exception, source_error)
        self.assertIsNone(source_tee.failure)

        # An intake refusal or cancellation survives later close failures.
        # Each constructed close actually releases its descriptor before failing.
        original_open = Path.open
        original_memfd_create = self.api.os.memfd_create
        original_close = os.close
        original_intake = self.api.validate_paired_fastq
        for initiating, cancel_at in ((self.api._Failure("deadline_exceeded"), None),
                                     (KeyboardInterrupt(), None), (SystemExit(9), None), (None, None),
                                     (self.api._Failure("deadline_exceeded"), "r2"),
                                     (None, "r1"), (self.api._Failure("input_identity_changed"), "memfd"),
                                     (SystemExit(8), "r2")):
            with self.subTest(snapshot_close_after=type(initiating).__name__, cancel_at=cancel_at):
                self.counter += 1
                close_work = self.work / ("snapshot-close-" + str(self.counter))
                close_work.mkdir()
                close_paths = (close_work / "input-r1.fastq", close_work / "input-r2.fastq")
                opened, descriptors, file_attempts, fd_attempts = [], [], [], []
                owned_descriptors = set()
                file_errors = {path: OSError(28, "Constructed snapshot close failure")
                               for path in close_paths}
                fd_error = OSError(5, "Constructed memfd close failure")
                cancellation = KeyboardInterrupt(cancel_at)
                if cancel_at in ("r1", "r2"):
                    file_errors[close_paths[int(cancel_at == "r2")]] = cancellation
                    fd_error = SystemExit("later memfd close")
                elif cancel_at == "memfd":
                    fd_error = cancellation
                expected = (cancellation if cancel_at and not isinstance(initiating, (KeyboardInterrupt, SystemExit))
                            else initiating if initiating is not None else file_errors[close_paths[1]])

                class ClosingSnapshot:
                    def __init__(stream, raw, path):
                        stream.raw, stream.path = raw, path

                    def __getattr__(stream, name):
                        return getattr(stream.raw, name)

                    def __enter__(stream):
                        return stream

                    def __exit__(stream, *exc):
                        stream.close()

                    def close(stream):
                        file_attempts.append(stream.path)
                        stream.raw.close()
                        raise file_errors[stream.path]

                def snapshot_open(path, *args, **kwargs):
                    raw = original_open(path, *args, **kwargs)
                    if path in close_paths:
                        opened.append(raw)
                        return ClosingSnapshot(raw, path)
                    return raw

                def capture_descriptor(*args, **kwargs):
                    fd = original_memfd_create(*args, **kwargs)
                    descriptors.append(fd)
                    owned_descriptors.add(fd)
                    return fd

                def close_descriptor(fd):
                    if fd in descriptors:
                        fd_attempts.append(fd)
                    original_close(fd)
                    owned_descriptors.discard(fd)
                    if descriptors and fd == descriptors[0]:
                        raise fd_error

                def refused_intake(left, right, profile):
                    left.read(1)
                    right.read(1)
                    left.failure = initiating
                    return SimpleNamespace(is_valid=False)

                try:
                    with ExitStack() as stack:
                        stack.enter_context(patch.object(Path, "open", new=snapshot_open))
                        stack.enter_context(patch.object(self.api.os, "memfd_create",
                                                         side_effect=capture_descriptor))
                        stack.enter_context(patch.object(self.api.os, "close",
                                                         side_effect=close_descriptor))
                        stack.enter_context(patch.object(
                            self.api, "validate_paired_fastq",
                            side_effect=original_intake if initiating is None else refused_intake))
                        with self.assertRaises(type(expected)) as caught:
                            self.api._snapshot_inputs(
                                r1, r2, input_profile, close_work, time.monotonic() + 10)
                    self.assertIs(caught.exception, expected)
                    if expected is cancellation and initiating is not None:
                        self.assertIs(expected.__cause__, initiating)
                    self.assertEqual(len(opened), 2)
                    self.assertCountEqual(file_attempts, close_paths)
                    self.assertTrue(all(stream.closed for stream in opened))
                    self.assertEqual(len(descriptors), 2)
                    self.assertCountEqual(fd_attempts, descriptors)
                    self.assertEqual(owned_descriptors, set())
                    for fd in descriptors:
                        with self.assertRaises(OSError):
                            os.fstat(fd)
                finally:
                    for stream in opened:
                        stream.close()
                    for fd in tuple(owned_descriptors):
                        try:
                            original_close(fd)
                        finally:
                            owned_descriptors.discard(fd)

    def test_t02_legacy_headers_refuse_before_native_work(self):
        r1, r2 = fixture_pair()
        r1 = b"@legacy/1\n" + r1.split(b"\n", 1)[1]
        self.public_refusal(r1, r2, bound_profile(r1, r2), "input_intake_refused")

    def test_t03_declared_digest_mismatch_refuses(self):
        r1, r2 = fixture_pair()
        profile = bound_profile(r1, r2)
        profile["r1"]["content_sha256"] = "0" * 64
        self.public_refusal(r1, r2, profile, "input_intake_refused")

    def test_t04_correctly_hashed_mate_mismatch_refuses(self):
        r1, r2 = fixture_pair()
        r2 = r2.replace(b":1101:1:1 2:", b":1101:999:1 2:", 1)
        self.public_refusal(r1, r2, bound_profile(r1, r2), "input_intake_refused")
        with patch.object(self.api, "_load_native_spawn",
                          side_effect=AssertionError("Ordinary index controls cannot load the native launcher")):
            self._exercise_t04_bound_index_replacement(qualify_pinned_runtime=False)

    @unittest.skipUnless(os.environ.get("OMNIGENIS_QUALIFY_PINNED_RUNTIME") == "1",
                         "Pinned-runtime qualification NOT_RUN; set OMNIGENIS_QUALIFY_PINNED_RUNTIME=1")
    def test_t04_pinned_runtime_bound_index_qualification(self):
        self._exercise_t04_bound_index_replacement(qualify_pinned_runtime=True)

    def _exercise_t04_bound_index_replacement(self, *, qualify_pinned_runtime):
        # Bound objects remain unchanged when the visible directory is replaced.
        # The explicit qualification also checks inheritance by an owned child.
        original, replacement, saved = (self.work / name for name in ("index-original", "index-other", "index-held"))
        original.mkdir()
        replacement.mkdir()
        expected, contents = {}, {}
        for suffix in self.api.INDEX_SUFFIXES:
            raw = ("verified-member:" + suffix).encode()
            contents[suffix] = raw
            (original / ("ref" + suffix)).write_bytes(raw)
            (replacement / ("ref" + suffix)).write_bytes(b"unverified-replacement")
            expected[suffix] = {"sha256": digest(raw), "size_bytes": len(raw)}
        # The currently verified member retains its initiating failure even
        # when its own close fails; previously registered members still close.
        real_index_open, real_index_close = os.open, os.close
        real_verify_index = self.api._verify_index_fd
        for initiating in (self.api._Failure("deadline_exceeded"), KeyboardInterrupt(), SystemExit(9)):
            with self.subTest(index_verification_cleanup=type(initiating).__name__):
                self.counter += 1
                refused_work = self.work / ("index-verification-" + str(self.counter))
                refused_work.mkdir()
                index_descriptors, index_closes, current_fd = [], [], []
                still_owned = set()
                close_failure = OSError(5, "Constructed current index close failure")

                def capture_index_open(path, *args, **kwargs):
                    fd = real_index_open(path, *args, **kwargs)
                    if Path(path) in tuple(original / ("ref" + suffix) for suffix in self.api.INDEX_SUFFIXES):
                        index_descriptors.append(fd)
                        still_owned.add(fd)
                    return fd

                def fail_second_verification(fd, *args, **kwargs):
                    if len(index_descriptors) == 2 and fd == index_descriptors[-1]:
                        current_fd.append(fd)
                        raise initiating
                    return real_verify_index(fd, *args, **kwargs)

                def close_index_fd(fd):
                    if fd not in still_owned:
                        return real_index_close(fd)
                    index_closes.append(fd)
                    real_index_close(fd)
                    still_owned.remove(fd)
                    if current_fd and fd == current_fd[0]:
                        raise close_failure

                try:
                    with patch.object(self.api.os, "open", side_effect=capture_index_open), \
                            patch.object(self.api, "_verify_index_fd", side_effect=fail_second_verification), \
                            patch.object(self.api.os, "close", side_effect=close_index_fd):
                        with self.assertRaises(type(initiating)) as caught:
                            self.api._bind_index_view(
                                original / "ref", refused_work, expected, time.monotonic() + 10)
                    self.assertIs(caught.exception, initiating)
                    self.assertEqual(len(index_descriptors), 2)
                    self.assertEqual(current_fd, [index_descriptors[1]])
                    self.assertCountEqual(index_closes, index_descriptors)
                    self.assertEqual(len(index_closes), 2)
                    self.assertFalse(still_owned)
                    for fd in index_descriptors:
                        with self.assertRaises(OSError):
                            os.fstat(fd)
                finally:
                    for fd in tuple(still_owned):
                        real_index_close(fd)
                        still_owned.remove(fd)

        # One failed owned-link unlink cannot skip the remaining owned links.
        retire_work = self.work / "index-retire-failure"
        retire_work.mkdir()
        retiring = self.api._bind_index_view(original / "ref", retire_work, expected, time.monotonic() + 10)
        real_index_unlink = os.unlink
        retained_names = tuple(retiring.link_identities)
        unknown_name = "unfamiliar-entry"
        os.fchmod(retiring.directory_fd, 0o700)
        (retiring.directory / unknown_name).write_bytes(b"leave unfamiliar bytes untouched")
        unlink_failure = PermissionError(13, "Constructed one owned-link unlink failure")
        unlink_attempts = []

        def deny_first_link(name, *args, **kwargs):
            if kwargs.get("dir_fd") == retiring.directory_fd and name in retained_names:
                unlink_attempts.append(name)
                if name == retained_names[0]:
                    raise unlink_failure
            return real_index_unlink(name, *args, **kwargs)

        try:
            with patch.object(self.api.os, "unlink", side_effect=deny_first_link):
                with self.assertRaises(PermissionError) as caught:
                    retiring.retire()
            self.assertIs(caught.exception, unlink_failure)
            self.assertEqual(unlink_attempts, list(retained_names))
            self.assertFalse(retiring.retired)
            self.assertTrue(retiring.directory.exists())
            self.assertTrue((retiring.directory / retained_names[0]).is_symlink())
            self.assertTrue(all(not (retiring.directory / name).exists() for name in retained_names[1:]))
            self.assertEqual((retiring.directory / unknown_name).read_bytes(),
                             b"leave unfamiliar bytes untouched")
        finally:
            for name in (*retained_names, unknown_name):
                try:
                    real_index_unlink(name, dir_fd=retiring.directory_fd)
                except FileNotFoundError:
                    pass
            retiring.close()

        child_work = self.work / "bound-index-child"
        child_work.mkdir()
        view = self.api._bind_index_view(original / "ref", child_work, expected, time.monotonic() + 10)
        self.addCleanup(view.close)
        self.failure("resource_limit_exceeded", lambda: self.api._owned_size(child_work))
        self.assertLess(self.api._owned_size(child_work, index_view=view), self.small_limits().disk_bytes)
        unowned = child_work / "unowned-link"
        unowned.symlink_to(original / ("ref" + self.api.INDEX_SUFFIXES[0]))
        self.failure("resource_limit_exceeded", lambda: self.api._owned_size(child_work, index_view=view))
        unowned.unlink()
        ready, release = child_work / "ready", child_work / "release"
        errors = []

        def replace_index_directory():
            try:
                until = time.monotonic() + 3
                while not ready.exists() and time.monotonic() < until:
                    time.sleep(0.01)
                if not ready.exists():
                    raise AssertionError("Small child did not reach the controlled read boundary")
                original.rename(saved)
                replacement.rename(original)
            except BaseException as error:
                errors.append(error)
            finally:
                release.write_bytes(b"go")

        code = ("from pathlib import Path\nimport sys,time\n"
                "Path('ready').write_bytes(b'ready')\n"
                "while not Path('release').exists():time.sleep(0.01)\n"
                "prefix=sys.argv[1]\n"
                + "suffixes=" + repr(self.api.INDEX_SUFFIXES) + "\n"
                + "print(b''.join(Path(prefix+s).read_bytes()for s in suffixes).hex(),flush=True)\n")
        updater = threading.Thread(target=replace_index_directory, daemon=True)
        if qualify_pinned_runtime:
            updater.start()
        try:
            if qualify_pinned_runtime:
                receipt = self.api._run_native(
                    [sys.executable, "-I", "-S", "-B", "-c", code, str(view.prefix)],
                    cwd=child_work, deadline=time.monotonic() + 10, limits=self.small_limits(),
                    stdout_path=child_work / "index.stdout", stderr_path=child_work / "index.stderr",
                    pass_fds=view.fds, index_view=view)
                self.assertEqual(receipt["status"], "PASS")
                self.assertEqual((child_work / "index.stdout").read_text().strip(),
                                 b"".join(contents[s] for s in self.api.INDEX_SUFFIXES).hex())
            else:
                original.rename(saved)
                replacement.rename(original)
                self.assertEqual(b"".join(Path(str(view.prefix) + suffix).read_bytes()
                                          for suffix in self.api.INDEX_SUFFIXES),
                                 b"".join(contents[s] for s in self.api.INDEX_SUFFIXES))
            self.assertEqual((original / "ref.0123").read_bytes(), b"unverified-replacement")
        finally:
            if updater.ident is not None:
                updater.join(4)
                self.assertFalse(updater.is_alive())
            if saved.exists():
                if original.exists():
                    original.rename(replacement)
                saved.rename(original)
            view.retire()
        self.assertFalse(errors)
        self.assertFalse(view.directory.exists())
        view.verify(time.monotonic() + 10)
        for suffix in self.api.INDEX_SUFFIXES:
            self.assertEqual((original / ("ref" + suffix)).read_bytes(), contents[suffix])
        changed = original / "ref.0123"
        changed.write_bytes(b"changed in place")
        changed.write_bytes(contents[".0123"])
        self.failure("index_identity_mismatch", lambda: view.verify(time.monotonic() + 10))

    def test_saved_result_rechecks_accounting_and_artifact_lineage(self):
        # One constructed pair supplies genuine immutable artifact bytes. No
        # native alignment or resource-pressure qualification is involved.
        with patch.object(self.api, "_run_native",
                          side_effect=AssertionError("No native saved-result regression")) as native:
            r1, r2 = make_pair_at([600])
            snapshot = self.snapshot(r1, r2)
            paths, _ = self.vectors(record_vectors(r1, r2, [600]))
            accounting = self.validate(snapshot, paths)
            self.assertEqual((accounting["pairs"], accounting["primary"], accounting["records"]),
                             (1, 2, 2))
            accepted = constructed_accepted(snapshot, r1, r2, paths, accounting)
            bam, bai = paths["bam_path"].read_bytes(), paths["bai_path"].read_bytes()
            result = self.api._promote(bam, bai, accepted)
            restored = self.api.PairedReadAlignmentResult(result._canonical_json, result.artifacts)
            self.assertTrue(restored.is_valid)
            self.assertEqual(restored, result)
            self.assertEqual(restored.to_dict()["raw_artifact_refs"],
                             [artifact.artifact_id for artifact in result.artifacts])
            for artifact in result.artifacts:
                self.assertTrue(self.api.verify_artifact_bytes(
                    artifact.to_manifest(), artifact.content).passed)

            refusal = self.api._refusal("native_execution_failed", validate_export=False)
            restored_refusal = self.api.PairedReadAlignmentResult(refusal._canonical_json, refusal.artifacts)
            self.assertFalse(restored_refusal.is_valid)
            self.assertEqual(restored_refusal.artifacts, ())
            self.assertEqual(restored_refusal, refusal)
            for original in (result, refusal):
                payload = original.to_dict()
                encoded = original._canonical_json
                self.assertEqual(encoded, canonical(payload))
                reordered = {key: payload[key] for key in reversed(tuple(payload))}
                noncanonical = (
                    ("whitespace", b" \n" + encoded + b"\n"),
                    ("key_order", json.dumps(reordered, sort_keys=False, separators=(",", ":"),
                                             ensure_ascii=True, allow_nan=False).encode("ascii")),
                    ("duplicate_status", b'{"canonical_status":' + canonical(payload["canonical_status"])
                     + b"," + encoded[1:]),
                )
                for encoding, altered_bytes in noncanonical:
                    with self.subTest(saved_status=payload["canonical_status"], saved_encoding=encoding):
                        # These encodings retain the exact parsed payload; the
                        # constructor must reject their noncanonical bytes.
                        self.assertNotEqual(altered_bytes, encoded)
                        self.assertEqual(json.loads(altered_bytes), payload)
                        self.failure("promotion_failed", lambda: self.api.PairedReadAlignmentResult(
                            altered_bytes, original.artifacts))

            for index, kind in enumerate(("bam", "bai")):
                with self.subTest(saved_reference=kind):
                    payload = result.to_dict()
                    unrelated = kind + ":sha256:" + digest(b"unrelated constructed " + kind.encode())
                    self.assertNotEqual(unrelated, payload["raw_artifact_refs"][index])
                    payload["raw_artifact_refs"][index] = unrelated
                    self.api._validate_export(payload)
                    self.failure("promotion_failed", lambda: self.api.PairedReadAlignmentResult(
                        canonical(payload), result.artifacts))
            payload = result.to_dict()
            payload["raw_artifact_refs"].reverse()
            self.failure("output_schema_failed", lambda: self.api.PairedReadAlignmentResult(
                canonical(payload), result.artifacts))

            for index, key in enumerate(("bam_artifact", "bai_artifact")):
                with self.subTest(saved_parent=key):
                    payload = result.to_dict()
                    original = result.artifacts[index]
                    parents = list(original.parent_artifact_ids)
                    prefix = parents[0].rsplit(":", 1)[0] + ":"
                    parents[0] = prefix + digest(b"foreign constructed parent " + key.encode())
                    self.assertNotEqual(parents[0], original.parent_artifact_ids[0])
                    values = {field.name: getattr(original, field.name) for field in fields(original)}
                    values["parent_artifact_ids"] = tuple(parents)
                    altered = type(original)(**values)
                    artifacts = list(result.artifacts)
                    artifacts[index] = altered
                    payload["canonical_payload"]["accepted_alignment"][key] = altered.to_manifest()
                    self.assertEqual(altered.content, original.content)
                    self.assertTrue(self.api.verify_artifact_bytes(
                        altered.to_manifest(), altered.content).passed)
                    self.api._validate_export(payload)
                    self.failure("promotion_failed", lambda: self.api.PairedReadAlignmentResult(
                        canonical(payload), tuple(artifacts)))

            # Each vector preserves the other arithmetic relations where
            # possible, so a saved result must repeat every promotion check.
            count_cases = (
                ("pair_count", {}, {"pair_count": 2}, "promotion_failed"),
                ("primary_pair_ratio", {"primary": 3, "primary_mapped": 3, "records": 3}, {},
                 "promotion_failed"),
                ("mapped_primary_sum", {"primary_mapped": 1}, {}, "promotion_failed"),
                ("nonprimary_union", {"secondary": 1}, {}, "promotion_failed"),
                ("overlap_bound", {"secondary": 1, "secondary_and_supplementary": 1}, {},
                 "promotion_failed"),
                ("record_total", {"records": 257}, {}, "promotion_failed"),
                ("no_coordinate_bound", {"no_coordinate": 1}, {}, "output_schema_failed"),
                ("orientation", {"orientation_restored_multiplicity_equal_FASTQ": False}, {},
                 "output_schema_failed"),
            )
            for name, count_changes, accepted_changes, expected_code in count_cases:
                with self.subTest(saved_accounting=name):
                    payload = result.to_dict()
                    altered = payload["canonical_payload"]["accepted_alignment"]
                    altered.update(accepted_changes)
                    altered["accounting"].update(count_changes)
                    if expected_code == "promotion_failed":
                        self.api._validate_export(payload)
                    self.failure(expected_code, lambda: self.api.PairedReadAlignmentResult(
                        canonical(payload), result.artifacts))
                    self.failure(expected_code, lambda: self.api._promote(bam, bai, altered))

            count_names = ("pairs", "primary", "primary_mapped", "primary_unmapped",
                           "secondary", "supplementary", "secondary_and_supplementary",
                           "nonprimary_union", "records", "no_coordinate")
            for name in ("pair_count", *count_names):
                with self.subTest(saved_integral_float=name):
                    payload = result.to_dict()
                    altered = payload["canonical_payload"]["accepted_alignment"]
                    target = altered if name == "pair_count" else altered["accounting"]
                    target[name] = float(target[name])
                    # Bounded JSON capture already rejects public float input;
                    # the accounting helper independently requires exact integers.
                    self.failure("output_schema_failed", lambda: self.api._validate_export(payload))
                    self.failure("output_schema_failed", lambda: self.api.PairedReadAlignmentResult(
                        canonical(payload), result.artifacts))
                    self.failure("output_schema_failed", lambda: self.api._promote(bam, bai, altered))
                    self.failure("promotion_failed", lambda: self.api._validate_accounting(altered))

            with self.subTest(saved_accounting="rounded_float_union"):
                payload = result.to_dict()
                altered = payload["canonical_payload"]["accepted_alignment"]
                counts = altered["accounting"]
                # These are scalar JSON values; they do not size any fixture
                # data, allocation or iteration. Float addition loses one here.
                counts.update(secondary=9007199254740992.0, supplementary=1,
                              secondary_and_supplementary=0,
                              nonprimary_union=9007199254740992.0,
                              records=9007199254740994.0)
                self.assertEqual(counts["secondary"] + counts["supplementary"],
                                 counts["nonprimary_union"])
                self.assertNotEqual(int(counts["secondary"]) + counts["supplementary"],
                                    int(counts["nonprimary_union"]))
                self.failure("output_schema_failed", lambda: self.api._validate_export(payload))
                self.failure("output_schema_failed", lambda: self.api.PairedReadAlignmentResult(
                    canonical(payload), result.artifacts))
                self.failure("output_schema_failed", lambda: self.api._promote(bam, bai, altered))
                self.failure("promotion_failed", lambda: self.api._validate_accounting(altered))
            native.assert_not_called()

    def test_t05a_constructed_complete_stream_and_lineage(self):
        r1, r2 = fixture_pair()
        snapshot = self.snapshot(r1, r2)
        records = record_vectors(r1, r2)
        for row, original in zip(records[:2], (fastq_records(r1, 1)[0], fastq_records(r2, 2)[0])):
            row.update(flag=77 if original[1] == 1 else 141, ref=-1, pos=-1, mapq=0, cigar=[],
                       next_ref=-1, next_pos=-1, tlen=0, seq=original[2], qual=original[3],
                       tags=[("RG", "Z", RG["ID"])])
        paths, _ = self.vectors(records)
        with patch.object(self.api, "_parse_sam_record", wraps=self.api._parse_sam_record) as parse_record:
            accounting = self.validate(snapshot, paths)
        self.assertEqual(parse_record.call_count, 3 * len(records))
        shared_names = parse_record.call_args_list[0].args[2]
        self.assertEqual(shared_names, {b"unit_ref": 0})
        self.assertTrue(all(call.args[2] is shared_names for call in parse_record.call_args_list))
        shifted_contigs = (("unused_ref", 50000),) + CONTIGS
        mapped_record = next(row for row in records if row["ref"] >= 0)
        shifted = self.api._parse_sam_record(sam_record(mapped_record).rstrip(b"\n"), shifted_contigs,
                                             {b"unused_ref": 0, b"unit_ref": 1})
        self.assertEqual((shifted.rid, shifted.next_rid), (1, 1))
        self.assertEqual(accounting["pairs"], 128)
        self.assertEqual(accounting["primary"], 256)
        self.assertEqual(accounting["primary_mapped"], 254)
        self.assertEqual(accounting["primary_unmapped"], 2)
        self.assertEqual(accounting["no_coordinate"], 2)
        self.assertTrue(accounting["orientation_restored_multiplicity_equal_FASTQ"])
        accepted = constructed_accepted(snapshot, r1, r2, paths, accounting)
        result = self.api._promote(paths["bam_path"].read_bytes(), paths["bai_path"].read_bytes(), accepted)
        self.assertTrue(result.is_valid)
        self.assertEqual(tuple(x.artifact_kind for x in result.artifacts), ("BAM", "BAI"))
        self.assertEqual(result.artifacts[1].parent_artifact_ids, (result.artifacts[0].artifact_id,))
        self.assertEqual(len(result.artifacts[0].parent_artifact_ids), 6)
        for artifact in result.artifacts:
            self.assertIs(type(artifact.content), bytes)
            self.assertEqual(artifact.sha256, digest(artifact.content))
            self.assertEqual(artifact.size_bytes, len(artifact.content))
            self.assertEqual(artifact.to_manifest()["sha256"], artifact.sha256)
        exported = result.to_dict()
        exported["canonical_payload"]["diagnostics"].append({"code": "malformed_output"})
        self.assertEqual(result.to_dict()["canonical_payload"]["diagnostics"], [])
        with self.assertRaises((FrozenInstanceError, AttributeError)):
            result.artifacts[0].content = b"changed"

        # A saved result with otherwise valid artifacts must repeat the
        # semantic accounting check at its public construction boundary.
        invalid = result.to_dict()
        invalid["canonical_payload"]["accepted_alignment"]["accounting"]["no_coordinate"] = 3
        self.failure("output_schema_failed", lambda: self.api._validate_export(invalid))
        self.failure("output_schema_failed", lambda: self.api.PairedReadAlignmentResult(
            canonical(invalid), result.artifacts))

        # Invalid/unknown statuses cannot smuggle accepted alignment data into
        # the schema-free refusal constructor. A genuine fixed refusal still
        # works when its deadline has expired and schema IO is unavailable.
        for alteration in ("accepted", "impossible-accounting", "unknown-status"):
            with self.subTest(saved_refusal_boundary=alteration):
                refused = self.api._payload(code="deadline_exceeded")
                if alteration == "unknown-status":
                    refused["canonical_status"] = "UNKNOWN"
                else:
                    accepted_payload = copy.deepcopy(result.to_dict()["canonical_payload"]["accepted_alignment"])
                    if alteration == "impossible-accounting":
                        accepted_payload["accounting"]["no_coordinate"] = 3
                    refused["canonical_payload"]["accepted_alignment"] = accepted_payload
                with patch.object(self.api, "_validate_export",
                                  side_effect=AssertionError("Refusal construction cannot reread schemas")):
                    self.failure("promotion_failed", lambda: self.api.PairedReadAlignmentResult(
                        canonical(refused), ()))
        with patch.object(self.api, "_validate_export",
                          side_effect=AssertionError("Expired refusal cannot reread schemas")):
            refused = self.api._refusal("deadline_exceeded", validate_export=False)
        self.assertEqual(refused.to_dict(), self.api._payload(code="deadline_exceeded"))

    def test_t05b_constructed_positions_two_seven_and_contig_end(self):
        # Exact record keys must preserve compact JSON, including escaping and
        # the optional SAM float projection, under the record-hashing budget.
        cigar = ((1, "M"),) + ((23, "P"),) * 32
        escaped = 'quoted" and backslash\\' * 16
        f = struct.pack("<f", 1.2345678)
        r = self.api._Record(b"unit", 65, 0, 0, 60, cigar, 0, 1, 0, b"A", b"!",
                             (("Za", "Z", escaped), ("Zb", "f", f)))
        for readback in (None, time.monotonic() + 30):
            encoded_float = f if readback is None else struct.pack("<f", float(format(struct.unpack("<f", f)[0], ".6g")))
            payload = ["unit", 65, 0, 0, 60, cigar, 0, 1, 0, "A", "!",
                       [("Za", "Z", escaped), ("Zb", "f", encoded_float.hex())]]
            self.assertEqual(self.api._record_hash(r, readback_deadline=readback),
                             hashlib.sha256(canonical(payload)).digest())
        with patch.object(self.api, "_rss", return_value=self.api.MAX_PARENT_RSS - 32):
            self.failure("resource_limit_exceeded", lambda: self.api._record_hash(r))
        self.failure("deadline_exceeded", lambda: self.api._record_hash(r, readback_deadline=time.monotonic()-1))

        # Physical-coordinate vectors, not a substitute for a native human oracle.
        starts = [1, 6, CONTIGS[0][1] - 400]
        r1, r2 = make_pair_at(starts)
        snapshot = self.snapshot(r1, r2)
        records = record_vectors(r1, r2, starts)
        self.assertEqual([records[0]["pos"] + 1, records[2]["pos"] + 1], [2, 7])
        self.assertEqual(reference_end(records[-1]), CONTIGS[0][1])
        paths, _ = self.vectors(records)
        self.assertEqual(self.validate(snapshot, paths)["primary"], 6)

        # The sorted BAM and both readbacks agree. Only the source @SQ varies.
        plain_header = header
        name, length = CONTIGS[0]
        sq = f"@SQ\tSN:{name}\tLN:{length}".encode()
        uri = b"\tUR:file:fixture-A"

        def sorted_header_with_uri(*args, **kwargs):
            return plain_header(*args, **kwargs).replace(sq + b"\n", sq + uri + b"\n", 1)

        with patch(__name__ + ".header", new=sorted_header_with_uri):
            with_uri, _ = self.vectors(records)
        original_source = paths["sam_path"].read_bytes()
        reordered = f"@SQ\tLN:{length}\tSN:{name}".encode() + uri
        for source_sq, derived, valid in ((reordered, with_uri, True),
                                          (sq, with_uri, False),
                                          (sq + uri, paths, False),
                                          (sq + b"\tUR:file:fixture-B", with_uri, False)):
            with self.subTest(source_sq=source_sq, sorted_has_uri=derived is with_uri):
                derived["sam_path"].write_bytes(original_source.replace(sq + b"\n", source_sq + b"\n", 1))
                if valid:
                    self.assertEqual(self.validate(snapshot, derived)["primary"], 6)
                else:
                    self.failure("header_reference_mismatch", lambda: self.validate(snapshot, derived))

        # Source SAM and physical BAM carry distinct binary32 identities even
        # when the full and indexed SAM readbacks print the same six digits.
        adjacent = struct.unpack("<f", bytes.fromhex("0100003f"))[0]
        records[0]["tags"].extend([("Zf", "f", adjacent), ("Za", "B", ("f", [adjacent, -0.0, adjacent]))])
        source, _ = self.vectors(records)
        for changed in (None, "scalar", "array"):
            with self.subTest(changed_float=changed):
                physical = copy.deepcopy(records)
                if changed == "scalar":
                    physical[0]["tags"][-2] = ("Zf", "f", 0.5)
                elif changed == "array":
                    physical[0]["tags"][-1] = ("Za", "B", ("f", [adjacent, -0.0, 0.5]))
                paths, _ = self.vectors(physical)
                paths["sam_path"] = source["sam_path"]
                for view in ("decoded_path", "indexed_path"):
                    text = paths[view].read_bytes().replace(str(adjacent).encode(), b"0.5")
                    paths[view].write_bytes(text)
                if changed is None:
                    self.assertEqual(self.validate(snapshot, paths)["primary"], 6)
                else:
                    self.failure("primary_accounting_mismatch", lambda: self.validate(snapshot, paths))

        # A wrong readback may itself round to the expected display value.
        # Check the observed value, including when its bits match physical BAM.
        for view, diagnostic in (("decoded_path", "malformed_output"), ("indexed_path", "index_validation_failed")):
            with self.subTest(incorrect_readback=view):
                paths, _ = self.vectors(records)
                for name in ("decoded_path", "indexed_path"):
                    if name != view:
                        paths[name].write_bytes(paths[name].read_bytes().replace(str(adjacent).encode(), b"0.5"))
                self.failure(diagnostic, lambda: self.validate(snapshot, paths))

    def test_t06_changed_owned_snapshot_refuses(self):
        snapshot = self.snapshot()
        before = snapshot.r1_path.read_bytes()
        os.chmod(snapshot.r1_path, 0o600)
        snapshot.r1_path.write_bytes(before[:-1] + b"!")
        self.failure("input_identity_changed", lambda: self.api._verify_snapshot(snapshot, time.monotonic() + 10))

    def resource_gate_refusal(self, target_class):
        """Exercise the real resource gate; only unrelated observations are stubbed."""
        profiles = self.api._load_profiles()
        reference, executor = profiles["reference"], profiles["executor"]
        directory = self.work / "resource-gate"
        directory.mkdir()
        paths = {"fasta": directory / "reference.fna", "fai": directory / "reference.fna.fai",
                 "dictionary": directory / "reference.dict", "bwa": directory / "bwa-mem2.sse41",
                 "samtools": directory / "samtools"}
        paths["fasta"].write_bytes(b">independent-unit\nACGT\n")
        paths["fai"].write_text("".join(
            f"{row['name']}\t{row['length']}\t0\t80\t81\n" for row in reference["contigs"]))
        paths["dictionary"].write_text("@HD\tVN:1.6\n" + "".join(
            f"@SQ\tSN:{row['name']}\tLN:{row['length']}\n" for row in reference["contigs"]))
        for name in ("bwa", "samtools"):
            paths[name].write_bytes(b"\0" * executor["executors"][name]["size_bytes"])
            paths[name].chmod(0o700)
        index_directory = directory / "index"
        index_directory.mkdir()
        prefix = index_directory / "reference"
        for suffix, expected in reference["index_files"].items():
            member = Path(str(prefix) + suffix)
            member.write_bytes(b"x" * expected["size_bytes"] if suffix == ".ann" else b"unit-index")
        if target_class == "index":
            target, pin, code = Path(str(prefix) + ".ann"), reference["index_files"][".ann"], "index_identity_mismatch"
        elif target_class == "executor":
            target, pin, code = paths["bwa"], executor["executors"]["bwa"], "executor_identity_mismatch"
        else:
            target, pin, code = paths[target_class], reference[target_class], "reference_identity_mismatch"
        resources = self.api.AlignmentResources(paths["fasta"], paths["fai"], paths["dictionary"], prefix,
                                                paths["bwa"], paths["samtools"], directory)
        real_verify = self.api._verify_file_identity
        real_index_verify = self.api._verify_index_fd
        real_sealed = self.api._sealed_copy
        real_resolve, real_read_text = Path.resolve, Path.read_text
        observed, index_descriptors = [], []

        def verify(path, expected_sha, expected_size, deadline, failure_code):
            if Path(path) == target:
                observed.append((Path(path), expected_sha, expected_size, failure_code))
                return real_verify(path, expected_sha, expected_size, deadline, failure_code)
            # Other already-qualified identities are outside this one refusal.
            return {"sha256": expected_sha, "size_bytes": expected_size}

        def verify_index(fd, expected, deadline):
            index_descriptors.append(fd)
            bound_path = Path(os.readlink(f"/proc/self/fd/{fd}"))
            if bound_path == target:
                self.assertEqual(expected, pin)
                self.assertEqual(self.api._fingerprint(os.fstat(fd)), self.api._fingerprint(target.stat()))
                self.assertEqual(self.api.fcntl.fcntl(fd, self.api.fcntl.F_GETFL) & os.O_ACCMODE, os.O_RDONLY)
                self.assertEqual(os.fstat(fd).st_size, pin["size_bytes"])
                self.assertNotEqual(digest(os.pread(fd, pin["size_bytes"], 0)), pin["sha256"])
                observed.append((bound_path, expected["sha256"], expected["size_bytes"], code))
                return real_index_verify(fd, expected, deadline)
            # Unrelated members are stubbed; the selected .ann uses the real FD digest gate.
            return {"sha256": expected["sha256"], "size_bytes": expected["size_bytes"],
                    "fingerprint": self.api._fingerprint(os.fstat(fd))}

        def sealed(path, expected, deadline, **kwargs):
            if Path(path) == target:
                return real_sealed(path, expected, deadline, **kwargs)
            return os.open(os.devnull, os.O_RDONLY), {"sha256": expected["sha256"],
                                                      "size_bytes": expected["size_bytes"]}

        def resolve(path, *args, **kwargs):
            if str(path).startswith("/usr/lib/omnigenis-unit-runtime/"):
                return path
            return real_resolve(path, *args, **kwargs)

        def read_text(path, *args, **kwargs):
            if path == Path("/proc/cpuinfo"):
                return f"processor : {min(os.sched_getaffinity(0))}\nflags : sse4_1\n\n"
            return real_read_text(path, *args, **kwargs)

        def command(_profiles, workspace, label, argv, deadline, **kwargs):
            output = workspace / (label + ".stdout")
            if label in ("bwa-libraries", "samtools-libraries"):
                name = label.split("-", 1)[0]
                value = "".join(
                    f"{soname} => /usr/lib/omnigenis-unit-runtime/{soname} (0x1)\n"
                    for soname in executor["runtime_library_sets"][name])
            elif label == "bwa-version":
                value = "2.2.1\n"
            elif label == "samtools-version":
                value = ("samtools 1.25\nUsing htslib 1.25\n"
                         "curses=no libcurl=no S3=no GCS=no plugins=no "
                         "libdeflate=no lzma=no bzip2=no htscodecs=1.6.7\n")
            else:
                raise AssertionError("Unexpected native dispatch in identity refusal")
            output.write_text(value)
            return output

        with ExitStack() as stack:
            stack.enter_context(patch.object(self.api, "_verify_file_identity", side_effect=verify))
            if target_class == "index":
                stack.enter_context(patch.object(self.api, "_verify_index_fd", side_effect=verify_index))
            stack.enter_context(patch.object(self.api, "_sealed_copy", side_effect=sealed))
            stack.enter_context(patch.object(self.api, "_command", side_effect=command))
            stack.enter_context(patch.object(Path, "resolve", new=resolve))
            stack.enter_context(patch.object(Path, "read_text", new=read_text))
            stack.enter_context(patch.object(self.api.platform, "system", return_value=executor["platform"]["system"]))
            stack.enter_context(patch.object(self.api.platform, "machine", return_value=executor["platform"]["machine"]))
            native = stack.enter_context(patch.object(self.api, "_run_native",
                                       side_effect=AssertionError("Native alignment must not occur")))
            promotion = stack.enter_context(patch.object(self.api, "_promote",
                                          side_effect=AssertionError("Artifacts must not be promoted")))
            self.failure(code, lambda: self.api._observe_resources(
                resources, directory, time.monotonic() + 30, profiles))
            native.assert_not_called()
            promotion.assert_not_called()
        self.assertEqual(observed, [(target, pin["sha256"], pin["size_bytes"], code)])
        for fd in index_descriptors:
            with self.assertRaises(OSError):
                os.fstat(fd)

    def identity_refusal(self, name, code):
        p = self.work / name
        p.write_bytes(b"independent synthetic identity bytes")
        before = p.read_bytes()
        self.failure(code, lambda: self.api._verify_file_identity(
            p, digest(b"different independently bound bytes"), len(before), time.monotonic() + 10, code,
        ))
        self.assertEqual(p.read_bytes(), before)

    def test_t07a_fasta_digest_mismatch_refuses(self):
        self.identity_refusal("reference.fna", "reference_identity_mismatch")
        self.resource_gate_refusal("fasta")

    def test_t07b_fai_digest_mismatch_refuses(self):
        self.identity_refusal("reference.fna.fai", "reference_identity_mismatch")
        self.resource_gate_refusal("fai")

    def test_t07c_dictionary_digest_mismatch_refuses(self):
        self.identity_refusal("reference.dict", "reference_identity_mismatch")
        self.resource_gate_refusal("dictionary")

    def test_t07d_native_index_digest_mismatch_refuses(self):
        self.identity_refusal("reference.ann", "index_identity_mismatch")
        self.resource_gate_refusal("index")

        inventory = self.work / "prefix-inventory"
        inventory.mkdir()
        prefix = inventory / "ref"
        for suffix in self.api.INDEX_SUFFIXES:
            Path(str(prefix) + suffix).write_bytes(b"constructed-member")
        self.api._index_inventory(prefix)
        self.failure("index_identity_mismatch", lambda: self.api._index_inventory(Path("relative-ref")))
        alias = self.work / "prefix-alias"
        alias.symlink_to(inventory, target_is_directory=True)
        self.failure("index_identity_mismatch", lambda: self.api._index_inventory(alias / "ref"))
        extra = inventory / "ref.unexpected"
        extra.write_bytes(b"unadmitted-sidecar")
        self.failure("index_identity_mismatch", lambda: self.api._index_inventory(prefix))
        extra.unlink()
        self.api._index_inventory(prefix)
        self.assertEqual({item.name for item in inventory.iterdir()},
                         {"ref" + suffix for suffix in self.api.INDEX_SUFFIXES})

    def test_t08a_wrong_read_group_refuses(self):
        r1, r2 = fixture_pair()
        snapshot = self.snapshot(r1, r2)
        wrong = dict(RG, SM="synthetic:another-sample")
        paths, _ = self.vectors(record_vectors(r1, r2), read_group=wrong)
        with self.assertRaises(self.api._Failure) as caught:
            self.validate(snapshot, paths)
        self.assertIn(caught.exception.code, {"header_reference_mismatch", "malformed_output", "unsafe_read_group"})

    def test_t08b_wrong_reference_header_refuses(self):
        r1, r2 = fixture_pair()
        snapshot = self.snapshot(r1, r2)
        paths, _ = self.vectors(record_vectors(r1, r2), contigs=(("different_unit_ref", 50000),))
        self.failure("header_reference_mismatch", lambda: self.validate(snapshot, paths))

    @_fixture_group_capable_pin()
    def discovery_observation(self, mode, *, capture_receipts=False,
                              initiating_error=None, failure_phase=None,
                              close_fault=None, cleanup_events=None, cpu_masks=None, close_exception=None):
        """Observe discovery through owned bytes without running a shell or tool."""
        self.counter += 1
        directory = self.work / ("discovery-" + str(self.counter))
        directory.mkdir()
        script = directory / "discovery-script"
        admitted = b"#!/bin/bash\nprintf 'admitted discovery bytes\\n'\n"
        changed = b"#!/bin/bash\nprintf 'replaced discovery bytes\\n'\n"
        script.write_bytes(admitted)
        script.chmod(0o700)
        profiles = self.api._load_profiles()
        executor = profiles["executor"]
        pin = {"sha256": digest(admitted), "size_bytes": len(admitted)}
        executor["system_tools"]["ldd"] = pin
        resources = self.unused_resources()
        executor_paths = {"bwa": Path(resources.bwa_executable),
                          "samtools": Path(resources.samtools_executable)}
        descriptors, executor_fds, observations = [], {}, []
        descriptor_roles, open_owned = {}, set()
        cleanup_events = [] if cleanup_events is None else cleanup_events
        close_failure = close_exception or OSError(5, "Constructed owned descriptor close failure")
        close_fault_raised = [False]
        real_verify = self.api._verify_file_identity
        real_sealed = self.api._sealed_copy
        real_run_native = self.api._run_native
        real_close = os.close
        real_affinity = os.sched_getaffinity
        checked_cpu = min(cpu_masks[0] if cpu_masks is not None else real_affinity(0))
        flags_checked, bootstrap_cpus = [False], []
        real_resolve, real_read_text = Path.resolve, Path.read_text
        child_pid = 2147483000
        child_waitable = False
        usage = SimpleNamespace(ru_maxrss=1, ru_utime=0.0, ru_stime=0.0)

        class DiscoveryComplete(Exception):
            pass

        def verify(path, expected_sha, expected_size, deadline, failure_code):
            if Path(path) in (Path("/usr/bin/ldd"), script):
                return real_verify(script, expected_sha, expected_size, deadline, failure_code)
            return {"sha256": expected_sha, "size_bytes": expected_size}

        def sealed(path, expected, deadline, **kwargs):
            if Path(path) == Path("/usr/bin/ldd"):
                role = "ldd"
                fd, identity = real_sealed(script, expected, deadline, **kwargs)
            else:
                role = "loader"
                fd = os.open(os.devnull, os.O_RDONLY)
                identity = {"sha256": expected["sha256"], "size_bytes": expected["size_bytes"]}
                for name, candidate in executor_paths.items():
                    if Path(path) == candidate:
                        executor_fds[name] = fd
                        role = name
            descriptors.append(fd)
            descriptor_roles[fd] = role
            open_owned.add(fd)
            return fd, identity

        def observed_close(fd):
            role = descriptor_roles.pop(fd, None)
            if role is None:
                return real_close(fd)
            event = {"role": role, "fd": fd, "closed": False, "injected_failure": False}
            cleanup_events.append(event)
            real_close(fd)
            open_owned.discard(fd)
            event["closed"] = True
            if role == close_fault and not close_fault_raised[0]:
                close_fault_raised[0] = True
                event["injected_failure"] = True
                raise close_failure

        def resolve(path, *args, **kwargs):
            if str(path).startswith("/usr/lib/omnigenis-unit-runtime/"):
                return path
            return real_resolve(path, *args, **kwargs)

        def read_text(path, *args, **kwargs):
            if path == Path("/proc/cpuinfo"):
                flags_checked[0] = True
                return f"processor : {checked_cpu}\nflags : sse4_1\n\n"
            return real_read_text(path, *args, **kwargs)

        def library_output(argv):
            target = int(str(argv[-1]).rsplit("/", 1)[1])
            name = next(name for name, fd in executor_fds.items() if fd == target)
            return "".join(
                f"{soname} => /usr/lib/omnigenis-unit-runtime/{soname} (0x1)\n"
                for soname in executor["runtime_library_sets"][name]).encode("ascii")

        def pipe_bytes(data):
            read_fd, write_fd = os.pipe()
            try:
                self.assertEqual(os.write(write_fd, data), len(data))
            finally:
                os.close(write_fd)
            return os.fdopen(read_fd, "rb", buffering=0)

        def popen(argv, **kwargs):
            # Only the owned pipe endpoints are real; the PID never reaches the OS.
            nonlocal child_waitable
            self.assertFalse(child_waitable)
            child_waitable = True
            bootstrap_cpus.append(int(argv[6]))
            return SimpleNamespace(pid=child_pid, returncode=None,
                                   stdout=pipe_bytes(library_output(argv)), stderr=pipe_bytes(b""))

        def peek(kind, pid, options):
            self.assertTrue(child_waitable)
            self.assertEqual((kind, pid, options), (os.P_PID, child_pid, os.WEXITED | os.WNOHANG | os.WNOWAIT))
            return SimpleNamespace(si_pid=pid, si_code=os.CLD_EXITED, si_status=0)

        def wait4(pid, options):
            nonlocal child_waitable
            self.assertTrue(child_waitable)
            self.assertEqual((pid, options), (child_pid, os.WNOHANG))
            child_waitable = False
            return child_pid, 0, usage

        def group_usage(pid):
            self.assertTrue(child_waitable)
            self.assertEqual(pid, child_pid)
            return 0, 0, [pid]

        def observe_command(argv, **kwargs):
            self.assertEqual(kwargs.get("cpu"), checked_cpu, "Dispatch lost the flag-checked CPU")
            if kwargs["execution_role"] != "DISCOVERY_ONLY":
                if failure_phase == "version":
                    raise initiating_error
                raise DiscoveryComplete()
            if not observations:
                if mode == "replace":
                    script.rename(directory / "original-script")
                    script.write_bytes(changed)
                    script.chmod(0o700)
                elif mode == "inplace":
                    script.write_bytes(changed)
                else:
                    self.assertEqual(mode, "unchanged")
            operand = str(argv[0])
            if operand.startswith("/proc/self/fd/"):
                fd = int(operand.rsplit("/", 1)[1])
                content = os.pread(fd, 1048576, 0)
                seals = self.api.fcntl.fcntl(fd, self.api.fcntl.F_GET_SEALS)
                fingerprint = self.api._fingerprint(os.fstat(fd))
            else:
                self.assertEqual(operand, "/usr/bin/ldd")
                fd, seals, fingerprint = None, None, None
                content = script.read_bytes()
            observation = {"argv": list(argv), "pass_fds": list(kwargs["pass_fds"]),
                           "fd": fd, "sha256": digest(content), "size_bytes": len(content),
                           "seals": seals, "fingerprint": fingerprint, "cpu": kwargs["cpu"]}
            observations.append(observation)
            if failure_phase == "discovery":
                raise initiating_error
            if capture_receipts:
                observation["receipt"] = real_run_native(argv, **kwargs)
                observation["bootstrap_cpu"] = bootstrap_cpus[-1]
            else:
                kwargs["stdout_path"].write_bytes(library_output(argv))
            return observation.get("receipt")

        if mode == "pre_capture_mismatch":
            script.write_bytes(changed)
        try:
            with ExitStack() as stack:
                if cpu_masks is not None:
                    stack.enter_context(patch.object(self.api.os, "sched_getaffinity",
                        side_effect=lambda pid: set(cpu_masks[1 if flags_checked[0] else 0])))
                stack.enter_context(patch.object(self.api, "_verify_file_identity", side_effect=verify))
                stack.enter_context(patch.object(self.api, "_sealed_copy", side_effect=sealed))
                stack.enter_context(patch.object(self.api, "_run_native", side_effect=observe_command))
                stack.enter_context(patch.object(self.api, "_limits", side_effect=lambda *a, **kw: self.small_limits()))
                stack.enter_context(patch.object(self.api, "_launch_native", side_effect=popen))
                stack.enter_context(patch.object(self.api.os, "waitid", side_effect=peek))
                stack.enter_context(patch.object(self.api.os, "wait4", side_effect=wait4))
                stack.enter_context(patch.object(self.api.os, "close", side_effect=observed_close))
                stack.enter_context(patch.object(self.api, "_group_usage", side_effect=group_usage))
                stack.enter_context(patch.object(self.api, "_signal_group", return_value=None))
                stack.enter_context(patch.object(Path, "resolve", new=resolve))
                stack.enter_context(patch.object(Path, "read_text", new=read_text))
                stack.enter_context(patch.object(self.api.platform, "system", return_value=executor["platform"]["system"]))
                stack.enter_context(patch.object(self.api.platform, "machine", return_value=executor["platform"]["machine"]))
                if mode == "pre_capture_mismatch":
                    self.failure("executor_identity_mismatch", lambda: self.api._observe_resources(
                        resources, directory, time.monotonic() + 20, profiles))
                elif cpu_masks is not None and checked_cpu not in cpu_masks[1]:
                    self.failure("executor_unavailable", lambda: self.api._observe_resources(
                        resources, directory, time.monotonic() + 20, profiles))
                    self.assertEqual(bootstrap_cpus, [])
                elif initiating_error is not None or close_fault is not None:
                    expected = (initiating_error if isinstance(initiating_error, (KeyboardInterrupt, SystemExit)) else
                                close_failure if isinstance(close_failure, (KeyboardInterrupt, SystemExit)) else
                                initiating_error if initiating_error is not None else close_failure)
                    with self.assertRaises(type(expected)) as caught:
                        self.api._observe_resources(resources, directory, time.monotonic() + 20, profiles)
                    self.assertIs(caught.exception, expected)
                    if close_fault is not None:
                        self.assertTrue(close_fault_raised[0])
                else:
                    with self.assertRaises(DiscoveryComplete):
                        self.api._observe_resources(resources, directory, time.monotonic() + 20, profiles)
            for fd in set(descriptors):
                with self.assertRaises(OSError):
                    os.fstat(fd)
            self.assertEqual(open_owned, set())
            if cpu_masks is not None and checked_cpu in cpu_masks[1]:
                self.assertEqual(bootstrap_cpus, [checked_cpu, checked_cpu])
            return observations, pin, executor_fds, script.read_bytes()
        finally:
            # This fallback is after every observation/assertion and does not
            # contribute to the product close-attempt evidence.
            for fd in tuple(open_owned):
                try:
                    real_close(fd)
                except OSError:
                    pass

    def test_t09a_executor_pin_mismatch_refuses(self):
        """Run ordinary executor controls with the production glibc files unavailable."""
        real_resolve = Path.resolve
        inspected = []

        def without_pinned_libraries(path, *args, **kwargs):
            if path in self.pinned_runtime_paths.values():
                inspected.append(path)
                raise FileNotFoundError(f"Unavailable production runtime: {path}")
            return real_resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", without_pinned_libraries):
            self.check_constructed_executor_controls()
        self.assertEqual(inspected, [])

    def check_constructed_executor_controls(self):
        # A close failure must preserve the exact initiating cancellation.
        # Only the owned empty descriptor is real; no executor is launched.
        sealed_original_close = os.close
        for initiating in (KeyboardInterrupt("Constructed sealed-copy interruption"),
                           SystemExit("Constructed sealed-copy exit")):
            with self.subTest(sealed_copy_cancellation=type(initiating).__name__):
                owned_fd = os.memfd_create("constructed-sealed-copy", os.MFD_CLOEXEC)
                closed, close_attempts = [False], []
                close_failure = OSError(5, "Constructed sealed-copy close failure")

                def close_after_owned_failure(fd):
                    if fd != owned_fd:
                        return sealed_original_close(fd)
                    close_attempts.append(fd)
                    sealed_original_close(fd)
                    closed[0] = True
                    raise close_failure

                try:
                    with ExitStack() as sealed_patches:
                        sealed_patches.enter_context(patch.object(
                            self.api, "_verify_file_identity", return_value={"constructed": True}))
                        sealed_patches.enter_context(patch.object(self.api.os, "access", return_value=True))
                        sealed_patches.enter_context(patch.object(
                            self.api.os, "memfd_create", return_value=owned_fd))
                        sealed_patches.enter_context(patch.object(
                            self.api, "_open_read", side_effect=initiating))
                        sealed_patches.enter_context(patch.object(
                            self.api.os, "close", side_effect=close_after_owned_failure))
                        with self.assertRaises(type(initiating)) as sealed_cancelled:
                            self.api._sealed_copy(
                                self.work / "constructed-executor",
                                {"sha256": "0" * 64, "size_bytes": 1},
                                time.monotonic() + 10)
                    self.assertIs(sealed_cancelled.exception, initiating)
                    self.assertEqual(close_attempts, [owned_fd])
                    with self.assertRaises(OSError) as closed_fd:
                        os.fstat(owned_fd)
                    self.assertEqual(closed_fd.exception.errno, 9)
                finally:
                    if not closed[0]:
                        sealed_original_close(owned_fd)

        self.identity_refusal("unexecuted-tool", "executor_identity_mismatch")
        self.resource_gate_refusal("executor")

        # CONSTRUCTED_TEST_ONLY: flag-check CPU 7, then lower the mask minimum
        # or remove CPU 7 before dispatch. Only pipe endpoints are real.
        for later_mask in ({3, 7}, {3}):
            with self.subTest(checked_cpu_after_affinity_change=sorted(later_mask)):
                observed, _, _, _ = self.discovery_observation(
                    "unchanged", capture_receipts=True, cpu_masks=({7}, later_mask))
                self.assertEqual(len(observed), 2 if 7 in later_mask else 1)
                self.assertTrue(all(row["cpu"] == 7 for row in observed))
                if 7 in later_mask:
                    self.assertTrue(all(row["receipt"]["cpu_affinity"] == [7] for row in observed))
                    self.assertTrue(all(row["bootstrap_cpu"] == 7 for row in observed))
                else:
                    self.assertTrue(all("receipt" not in row for row in observed))

        # Proc numeric fields are ASCII; filenames need no ASCII restriction.
        trace = self.api._RuntimeTrace(self.constructed_runtime_fixture(), time.monotonic() + 10)
        self.addCleanup(trace.close)
        maps = b"1000-2000 r--p 00000000 00:01 7 /tmp/unit-" + bytes((195, 169)) + b"\n"
        with patch.object(self.api, "_open_read", return_value=io.BytesIO(maps)):
            rows = trace._maps(12345)
        self.assertEqual(rows[0][0:2], (0x1000, 0x2000))
        self.assertEqual(rows[0][5].encode("ascii", "surrogateescape"),
                         b"/tmp/unit-" + bytes((195, 169)))

        for mode in ("replace", "inplace"):
            with self.subTest(discovery_original=mode):
                observed, pin, targets, current = self.discovery_observation(mode)
                self.assertEqual(len(observed), 2)
                self.assertNotEqual(digest(current), pin["sha256"])
                self.assertTrue(all(row["sha256"] == pin["sha256"] for row in observed))
                self.assertTrue(all(row["size_bytes"] == pin["size_bytes"] for row in observed))
                self.assertEqual(observed[0]["fd"], observed[1]["fd"])
                self.assertIsNotNone(observed[0]["fd"])
                self.assertNotIn(observed[0]["fd"], targets.values())
                for row, name in zip(observed, ("bwa", "samtools")):
                    self.assertEqual(row["argv"], [f"/proc/self/fd/{row['fd']}",
                                                    f"/proc/self/fd/{targets[name]}"])
                    self.assertEqual(row["pass_fds"], [row["fd"], targets[name]])
                    self.assertEqual(row["seals"] & 15, 15)
        observed, _, _, _ = self.discovery_observation("pre_capture_mismatch")
        self.assertEqual(observed, [])


        # Discovery cleanup must preserve its initiating failure while every
        # later owned descriptor still receives its own close attempt.
        for role, phase in (("ldd", "discovery"), ("bwa", "version"), ("loader", "version")):
            with self.subTest(discovery_cancel_at=role):
                initiating, cancel = self.api._Failure("deadline_exceeded"), SystemExit(role)
                events = []
                self.discovery_observation("unchanged", initiating_error=initiating, failure_phase=phase,
                                           close_fault=role, close_exception=cancel, cleanup_events=events)
                self.assertIs(cancel.__cause__, initiating)
                self.assertEqual([e["role"] for e in events], ["ldd", "bwa", "samtools"] +
                                 (["loader"] if phase == "version" else []))
                self.assertTrue(all(e["closed"] for e in events))
        for close_role, phase, initial_kind in (
                ("ldd", "discovery", "deadline_exceeded"),
                ("ldd", "discovery", "KeyboardInterrupt"),
                ("bwa", "version", "deadline_exceeded"),
                ("ldd", None, None)):
            with self.subTest(discovery_cleanup=close_role,
                              phase=phase, initial_failure=initial_kind):
                initial = (KeyboardInterrupt() if initial_kind == "KeyboardInterrupt"
                           else self.api._Failure(initial_kind) if initial_kind else None)
                close_events = []
                self.discovery_observation(
                    "unchanged", initiating_error=initial, failure_phase=phase,
                    close_fault=close_role, cleanup_events=close_events)
                expected_roles = (["ldd", "bwa", "samtools", "loader"]
                                  if phase == "version" else ["ldd", "bwa", "samtools"])
                self.assertEqual([event["role"] for event in close_events], expected_roles)
                self.assertTrue(all(event["closed"] for event in close_events))
                self.assertEqual(
                    [event["role"] for event in close_events if event["injected_failure"]],
                    [close_role])

        observed, pin, targets, _ = self.discovery_observation("replace", capture_receipts=True)
        self.assertEqual(len(observed), 2)
        for row, name in zip(observed, ("bwa", "samtools")):
            self.assertEqual(row["sha256"], pin["sha256"])
            self.assertEqual(row["argv"], [f"/proc/self/fd/{row['fd']}",
                                            f"/proc/self/fd/{targets[name]}"])
            receipt = row["receipt"]
            self.assertEqual(receipt["status"], "PASS")
            self.assertEqual(receipt["execution_role"], "DISCOVERY_ONLY")
            self.assertEqual(receipt["runtime_binding"],
                             {"status": "NOT_APPLICABLE", "role": "DISCOVERY_ONLY"})
            binding = receipt["discovery_binding"]
            self.assertEqual(binding["method"], "sealed-script-descriptor-v1")
            self.assertEqual(binding["status"], "PASS")
            self.assertEqual(binding["source_path"], "/usr/bin/ldd")
            self.assertEqual(binding["fd"], row["fd"])
            self.assertEqual(binding["sha256"], pin["sha256"])
            self.assertEqual(binding["size_bytes"], pin["size_bytes"])
            self.assertEqual(binding["fingerprint"], row["fingerprint"])
            self.assertEqual(binding["seals"] & binding["required_seals"], 15)
            self.assertEqual(binding["required_seals"], 15)
            self.assertEqual(receipt["pass_fds"], [row["fd"], targets[name]])

    def assert_native_control_retired(self):
        """Bound fixture sequencing without clearing or retiring native custody."""
        owner = self.api._NATIVE_CUSTODY_SLOT[0]
        self.assertIs(type(owner), self.api._NativeCustody)
        self.assertEqual(owner.owner_pid, os.getpid())
        self.assertFalse(owner.active)
        output = owner.output
        if output is not None:
            self.assertTrue(output.done.wait(1), "Refused command writer did not finish")
            if output.thread.ident is not None:
                output.thread.join(timeout=1)
            self.assertFalse(output.thread.is_alive())
            self.assertTrue(output.resources_closed)
            self.assertTrue(all(stream.closed for stream in output.streams.values()))
        self.assertIs(self.api._NATIVE_CUSTODY_SLOT[0], owner)
        self.assertTrue(owner.releasable(), "Refused command custody is not retired")

    @unittest.skipUnless(os.environ.get("OMNIGENIS_QUALIFY_PINNED_RUNTIME") == "1",
                         "Set OMNIGENIS_QUALIFY_PINNED_RUNTIME=1 to qualify the pinned loader and libc")
    def test_t09b_owned_nonzero_exit_refuses(self):
        """Qualify the live loader and libc when explicitly requested."""
        wanted = self.require_pinned_runtime()
        guard = self.pinned_runtime_fixture(wanted)
        self.failure("native_execution_failed",
                     lambda: self.run_small("raise SystemExit(7)", self.small_limits()))
        self.assertTrue((self.work / "child.stderr").exists())
        self.assert_native_control_retired()

        receipt, work = self.run_runtime_fixture(guard)
        binding = receipt["runtime_binding"]
        self.assertEqual(receipt["status"], "PASS")
        self.assertTrue(binding["complete"])
        self.assertTrue(binding["executable_observed"])
        self.assertTrue(binding["initial_loader_observed"])
        self.assertEqual(binding["required_libraries"], binding["observed_libraries"])
        self.assertEqual(binding["remaining_tracees"], 0)
        self.assertGreater(binding["mapping_events"], 0)
        self.assertEqual((work / "child.stdout").read_bytes(), b"")
        self.assertEqual((work / "child.stderr").read_bytes(), b"")
        self.check_pinned_image_mismatches(guard)
        self.check_pinned_trace_deadlines(guard, wanted)

    def check_pinned_image_mismatches(self, guard):
        # These tiny native controls attest runtime image collection only.
        # They do not execute an aligner or qualify the scientific fixture.
        libraries = list(copy.deepcopy(guard.libraries))
        libraries[1]["sha256"] = "0" * 64
        self.failure("executor_identity_mismatch", lambda: self.run_runtime_fixture(
            self.api._RuntimeGuard(guard.loader_fd, guard.executable_fd, guard.executable,
                                   tuple(libraries), guard.profile_digest), label="wrong-library"))
        self.assert_native_control_retired()
        self.failure("executor_identity_mismatch", lambda: self.run_runtime_fixture(
            self.api._RuntimeGuard(guard.loader_fd, guard.executable_fd, guard.executable,
                                   guard.libraries[:1], guard.profile_digest), label="missing-library"))
        self.assert_native_control_retired()
        profile = json.loads((ROOT / "resources/executor-profiles/bwa-mem2-2.3-sse41-samtools-1.25-v1.json").read_text())
        extra = next(row for row in profile["runtime_libraries"] if row["soname"] == "libz.so.1")
        self.failure("executor_identity_mismatch", lambda: self.run_runtime_fixture(
            self.api._RuntimeGuard(guard.loader_fd, guard.executable_fd, guard.executable,
                                   (*guard.libraries, extra), guard.profile_digest), label="extra-library"))
        self.assert_native_control_retired()

        # Redirect only this owned child to a private altered libc image.
        # Appended bytes leave its ELF segments readable but change identity.
        system_libc = self.pinned_runtime_paths["libc.so.6"].resolve(strict=True)
        libc_bytes = system_libc.read_bytes()
        admitted = next(row for row in guard.libraries if row["soname"] == "libc.so.6")
        self.assertEqual(digest(libc_bytes), admitted["sha256"])
        redirected_libraries = self.work / "redirected-libraries"
        redirected_libraries.mkdir()
        (redirected_libraries / "libc.so.6").write_bytes(libc_bytes + bytes((0,)))
        original_bootstrap = self.api._NATIVE_BOOTSTRAP
        marker = "os.execv(sys.argv[6],sys.argv[6:])\n"
        self.assertEqual(original_bootstrap.count(marker), 1)
        replacement = ("native=list(sys.argv[6:])\n"
                       + "native[1:1]=['--library-path'," + ascii(str(redirected_libraries)) + "]\n"
                       + "os.execv(native[0],native)\n")
        redirected_bootstrap = original_bootstrap.replace(marker, replacement)
        with patch.object(self.api, "_NATIVE_BOOTSTRAP", redirected_bootstrap):
            self.failure("executor_identity_mismatch",
                         lambda: self.run_runtime_fixture(guard, label="redirected-cohort"))
            self.assert_native_control_retired()
        refusal_path = self.work / f"redirected-cohort-{self.counter}" / "child.stdout.receipt.json"
        refusal = json.loads(refusal_path.read_text())
        self.assertEqual(refusal["status"], "FAIL")
        self.assertEqual(refusal["runtime_binding"]["status"], "FAIL")
        self.assertFalse(refusal["runtime_binding"]["complete"])
        self.assertEqual(refusal["bootstrap"]["code_sha256"], digest(redirected_bootstrap.encode("ascii")))
        self.assertEqual(digest(system_libc.read_bytes()), admitted["sha256"])

    def check_pinned_trace_deadlines(self, guard, wanted):
        receipts = self.capture_command_receipts()
        # An unavailable tracing primitive after a real exec cannot turn into
        # an unverified success, and the stopped child must be reaped.
        original_ptrace = self.api._RuntimeTrace._ptrace
        original_popen = self.api._launch_native
        child_pids = []

        def deny_syscall_info(trace, request, tid, addr=0, data=0):
            if request == 0x420E:
                raise self.api._Failure("executor_unavailable")
            return original_ptrace(trace, request, tid, addr, data)

        def capture_child(*args, **kwargs):
            proc = original_popen(*args, **kwargs)
            child_pids.append(proc.pid)
            return proc

        with patch.object(self.api._RuntimeTrace, "_ptrace", deny_syscall_info), \
                patch.object(self.api, "_launch_native", side_effect=capture_child):
            self.failure("executor_unavailable",
                         lambda: self.run_runtime_fixture(guard, label="trace-unavailable"))
            self.assert_native_control_retired()
        self.assertEqual(len(child_pids), 1)
        for pid in child_pids:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        failure_path = self.work / f"trace-unavailable-{self.counter}" / "child.stdout.receipt.json"
        refusal = self.command_receipt_evidence(failure_path, receipts)
        self.assertEqual(refusal["status"], "FAIL")
        self.assertEqual(refusal["runtime_binding"]["status"], "FAIL")
        self.assertFalse(refusal["runtime_binding"]["complete"])
        self.assertEqual(refusal["runtime_binding"]["remaining_tracees"], 0)

        # Final image verification is part of the command's effective deadline.
        # The clock changes only after the real verifier has completed.
        original_finish = self.api._RuntimeTrace.finish
        original_monotonic = time.monotonic
        original_rss = self.api._rss
        for mode, command_wall, shared_wall, advance in (
                ("command_deadline", 5, 30, 6.0),
                ("shared_deadline", 60, 30, 31.0),
                ("within_budget", 5, 30, 0.0),
                ("rss_command_deadline", 5, 30, 6.0),
                ("rss_shared_deadline", 60, 30, 31.0),
                ("rss_within_budget", 5, 30, 0.125)):
            with self.subTest(final_runtime_verification=mode):
                work = self.work / ("post-verification-" + mode)
                work.mkdir()
                clock_offset, completed = [0.0], []
                rss_armed, rss_observations = [False], []
                child_pids.clear()

                def finish_then_advance(trace):
                    original_finish(trace)
                    completed.append(trace)
                    if mode.startswith("rss_"):
                        rss_armed[0] = True
                    else:
                        clock_offset[0] = advance

                def controlled_monotonic():
                    return original_monotonic() + clock_offset[0]

                def rss_then_advance(pid=None):
                    observed = original_rss(pid)
                    if rss_armed[0] and pid is None:
                        rss_armed[0] = False
                        rss_observations.append(observed)
                        clock_offset[0] = advance
                    return observed

                shared_deadline = original_monotonic() + shared_wall
                with patch.object(self.api._RuntimeTrace, "finish", new=finish_then_advance), \
                        patch.object(self.api.time, "monotonic", side_effect=controlled_monotonic), \
                        patch.object(self.api, "_rss", side_effect=rss_then_advance), \
                        patch.object(self.api, "_launch_native", side_effect=capture_child):
                    def run_verified():
                        return self.api._run_native(
                            [f"/proc/self/fd/{guard.executable_fd}"], cwd=work,
                            deadline=shared_deadline, limits=self.small_limits(wall=command_wall),
                            stdout_path=work / "command.stdout", stderr_path=work / "command.stderr",
                            runtime_guard=guard, execution_role="SCIENTIFIC_EXECUTOR",
                            cpu=min(os.sched_getaffinity(0)))

                    within_budget = mode in ("within_budget", "rss_within_budget")
                    if within_budget:
                        receipt = run_verified()
                        self.assertEqual(receipt["status"], "PASS")
                    else:
                        self.failure("deadline_exceeded", run_verified)
                        self.assert_native_control_retired()
                self.assertEqual(len(completed), 1)
                if mode.startswith("rss_"):
                    self.assertFalse(rss_armed[0])
                    self.assertEqual(len(rss_observations), 1)
                    self.assertLessEqual(rss_observations[0], self.api.MAX_PARENT_RSS)
                else:
                    self.assertEqual(rss_observations, [])
                self.assertEqual(len(child_pids), 1)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pids[0], 0)
                saved = self.command_receipt_evidence(work / "command.stdout.receipt.json", receipts)
                self.assertEqual(saved["status"], "PASS" if within_budget else "FAIL")
                self.assertTrue(saved["runtime_binding"]["complete"])
                self.assertEqual(saved["runtime_binding"]["remaining_tracees"], 0)
                if not within_budget:
                    self.assertEqual(saved["diagnostic"], "deadline_exceeded")

        sleep_guard = self.pinned_runtime_fixture(wanted, "sleep")
        child_pids.clear()
        with patch.object(self.api, "_launch_native", side_effect=capture_child):
            self.failure("deadline_exceeded",
                         lambda: self.run_runtime_fixture(sleep_guard, label="traced-deadline",
                                                          wall=1, arguments=("30",)))
            self.assert_native_control_retired()
        self.assertEqual(len(child_pids), 1)
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pids[0], 0)
        failure_path = self.work / f"traced-deadline-{self.counter}" / "child.stdout.receipt.json"
        refusal = self.command_receipt_evidence(failure_path, receipts)
        self.assertEqual(refusal["diagnostic"], "deadline_exceeded")
        self.assertEqual(refusal["runtime_binding"]["remaining_tracees"], 0)
        self.assertFalse(refusal["runtime_binding"]["complete"])

    def test_t10a_truncated_physical_bam_refuses(self):
        r1, r2 = fixture_pair()
        snapshot = self.snapshot(r1, r2)
        paths, _ = self.vectors(record_vectors(r1, r2))
        paths["bam_path"].write_bytes(paths["bam_path"].read_bytes()[:-len(BGZF_EOF) - 6])
        self.failure("truncated_output", lambda: self.validate(snapshot, paths))

    def test_bgzf_admission_precedes_decode_and_piece_copy(self):
        payload = b"A" * 65536
        physical = self.work / "bgzf-admission.bgzf"
        physical.write_bytes(bgzf_block(payload) + BGZF_EOF)
        for stage in ("physical-read", "inflate"):
            with self.subTest(bgzf_admission=stage):
                reader = self.api._BgzfReader(physical, time.monotonic() + 10)
                reads = []
                original_read = reader.stream.read

                def read(size):
                    reads.append(size)
                    return original_read(size)

                def rss():
                    exhausted = stage == "physical-read" or len(reads) == 3
                    return self.api.MAX_PARENT_RSS - 1 if exhausted else 0

                try:
                    with patch.object(reader.stream, "read", side_effect=read), \
                            patch.object(self.api, "_rss", side_effect=rss), \
                            patch.object(zlib, "decompressobj",
                                         side_effect=AssertionError("Inflater started without prospective headroom")) as inflate:
                        self.failure("resource_limit_exceeded", reader._block)
                    self.assertEqual(len(reads), 0 if stage == "physical-read" else 3)
                    inflate.assert_not_called()
                    self.assertEqual((reader.buffer, reader.pos, reader.decoded, reader.compressed, reader.blocks),
                                     (b"", 0, 0, 0, {}))
                finally:
                    reader.close()

        copies = []

        class ObservedBlock(bytes):
            def __getitem__(self, key):
                copies.append(key)
                return super().__getitem__(key)

        reader = self.api._BgzfReader(physical, time.monotonic() + 10)
        try:
            reader.buffer = ObservedBlock(payload)
            with patch.object(self.api, "_rss", return_value=self.api.MAX_PARENT_RSS - 1):
                self.failure("resource_limit_exceeded", lambda: reader.read(1024))
            self.assertEqual(copies, [])
            self.assertEqual((reader.pos, reader.buffer_pos), (0, 0))
            with patch.object(self.api, "_rss", return_value=0):
                self.assertEqual(reader.read(1024), payload[:1024])
            self.assertEqual(copies, [slice(0, 1024)])
            self.assertEqual((reader.pos, reader.buffer_pos), (1024, 1024))
        finally:
            reader.close()

        # A first resident piece must not authorize decoding the next block
        # after the remaining headroom is exhausted.
        piece = payload[:32768]
        encoded = bgzf_block(piece)
        spanning = self.work / "bgzf-next-block-admission.bgzf"
        spanning.write_bytes(encoded + encoded + BGZF_EOF)
        reader = self.api._BgzfReader(spanning, time.monotonic() + 10)
        try:
            with patch.object(self.api, "_rss", side_effect=lambda:
                              self.api.MAX_PARENT_RSS - 1 if reader.pos else 0):
                self.failure("resource_limit_exceeded", lambda: reader.read(2 * len(piece)))
            self.assertEqual((reader.pos, reader.decoded, reader.compressed),
                             (len(piece), len(piece), len(encoded)))
            self.assertEqual(reader.blocks, {0: (0, len(piece))})
        finally:
            reader.close()

        reader = self.api._BgzfReader(physical, time.monotonic() + 10)
        try:
            self.assertEqual(reader.read(len(payload)), payload)
            self.assertEqual(reader.read(1, at_eof=True), b"")
            reader.finish()
        finally:
            reader.close()

    def test_t10b_middle_block_crc_refuses(self):
        r1, r2 = fixture_pair()
        snapshot = self.snapshot(r1, r2)
        paths, blocks = self.vectors(record_vectors(r1, r2))
        self.assertGreaterEqual(len(blocks), 3)
        _, _, offset, length = blocks[len(blocks) // 2]
        broken = bytearray(paths["bam_path"].read_bytes())
        broken[offset + length - 8] ^= 1
        paths["bam_path"].write_bytes(broken)
        self.failure("output_checksum_error", lambda: self.validate(snapshot, paths))

        # A record can span many valid physical blocks. Model the RSS after its
        # decoded pieces are resident, immediately before a second copy is needed.
        pieces = [bytes([i]) * 1024 for i in range(16)]
        expected = b"".join(pieces)
        physical = self.work / "spanning-record.bgzf"
        physical.write_bytes(b"".join(bgzf_block(piece) for piece in pieces) + BGZF_EOF)
        page = os.sysconf("SC_PAGE_SIZE")
        result_allocation = ((sys.getsizeof(expected) + page - 1) // page) * page
        for headroom, fits in ((len(expected) - 1, False), (result_allocation, False),
                               (result_allocation + page, True)):
            with self.subTest(join_headroom=headroom):
                reader = self.api._BgzfReader(physical, time.monotonic() + 30)
                try:
                    def resident_bytes():
                        return self.api.MAX_PARENT_RSS - headroom if reader.pos == len(expected) else 0

                    with patch.object(self.api, "_rss", side_effect=resident_bytes):
                        if not fits:
                            self.failure("resource_limit_exceeded", lambda: reader.read(len(expected)))
                        else:
                            self.assertEqual(reader.read(len(expected)), expected)
                    if fits:
                        self.assertEqual(reader.read(1, at_eof=True), b"")
                        reader.finish()
                finally:
                    reader.close()

        # Capture grows separately after the physical reader returns. Transfer
        # the owned bytes to the quality-repair caller without copying them.
        payload = b"AB" * 128
        calls = []
        def physical_read(n, *, at_eof=False):
            calls.append(n)
            return payload[:n]

        physical_reader = SimpleNamespace(read=physical_read, deadline=time.monotonic() + 30)
        capture = self.api._CapturedBamReader(physical_reader)
        self.assertEqual(capture.read(4), payload[:4])
        with patch.object(self.api, "_rss", return_value=self.api.MAX_PARENT_RSS):
            self.failure("resource_limit_exceeded", lambda: capture.read(len(payload)))
        self.assertEqual(capture.data, payload[:4])
        self.assertEqual(capture.read(len(payload)), payload)
        with patch.object(self.api, "MAX_RECORD_BYTES", len(payload)):
            self.failure("resource_limit_exceeded", lambda: capture.read(1))
        self.assertEqual(calls, [4, len(payload), len(payload)])
        owned = capture.data
        with patch.object(self.api, "_rss", return_value=self.api.MAX_PARENT_RSS):
            self.assertIs(capture.take(), owned)
        self.assertEqual(owned, payload[:4] + payload)
        self.assertEqual(capture.read(2), payload[:2])
        self.assertEqual(capture.take(), payload[:2])
        self.assertEqual(owned, payload[:4] + payload)

    def test_t11a_missing_primary_refuses(self):
        r1, r2 = fixture_pair()
        snapshot = self.snapshot(r1, r2)
        paths, _ = self.vectors(record_vectors(r1, r2)[1:])
        self.failure("primary_accounting_mismatch", lambda: self.validate(snapshot, paths))

    def test_t11b_extra_primary_refuses(self):
        r1, r2 = fixture_pair()
        snapshot = self.snapshot(r1, r2)
        records = record_vectors(r1, r2)
        records.append(copy.deepcopy(records[0]))
        paths, _ = self.vectors(records)
        self.failure("primary_accounting_mismatch", lambda: self.validate(snapshot, paths))

    def test_t12_duplicate_cluster_occurrences_are_preserved(self):
        r1, r2 = fixture_pair()
        r1 = r1.replace(b":1101:2:2 1:", b":1101:1:1 1:", 1)
        r2 = r2.replace(b":1101:2:2 2:", b":1101:1:1 2:", 1)
        snapshot = self.snapshot(r1, r2)
        first_qname = fastq_records(r1, 1)[0][0]
        self.assertEqual(sum(count for (qname, mate, _, _), count in snapshot.expected_reads.items()
                             if qname == first_qname and mate == 1), 2)
        paths, _ = self.vectors(record_vectors(r1, r2))
        accounting = self.validate(snapshot, paths)
        self.assertEqual(accounting["primary"], 256)
        self.assertTrue(accounting["orientation_restored_multiplicity_equal_FASTQ"])

        # CONSTRUCTED_TEST_ONLY: preserve original occurrence pairs, not just mate marginals.
        crossed = copy.deepcopy(record_vectors(r1, r2))
        for left, right in ((crossed[0], crossed[3]), (crossed[2], crossed[1])):
            left["next_pos"], right["next_pos"] = right["pos"], left["pos"]
            width = max(reference_end(left), reference_end(right)) - min(left["pos"], right["pos"])
            left["tlen"] = width if left["pos"] <= right["pos"] else -width
            right["tlen"] = -left["tlen"]
        crossed_paths, _ = self.vectors(crossed)
        self.failure("primary_accounting_mismatch", lambda: self.validate(snapshot, crossed_paths))
        colliding = record_vectors(r1, r2, [600, 600] + [600 + i * 311 for i in range(2, 128)])
        self.assertNotEqual(colliding[0]["seq"], colliding[2]["seq"])
        collision_paths, _ = self.vectors(colliding)
        self.assertEqual(self.validate(snapshot, collision_paths)["primary"], 256)
        one = b"\n".join(r1.split(b"\n")[:4]) + b"\n"
        two = b"\n".join(r2.split(b"\n")[:4]) + b"\n"
        identical_snapshot = self.snapshot(one * 2, two * 2)
        identical_paths, _ = self.vectors(record_vectors(one * 2, two * 2, [1000, 1000]))
        self.assertEqual(self.validate(identical_snapshot, identical_paths)["primary"], 4)

    def test_t13a_nonconstant_reverse_qualities_and_full_intake_length(self):
        r1, r2 = make_pair_at([1000], read_length=1000, eol=b"\r\n", include_n=True)
        snapshot = self.snapshot(r1, r2)
        records = record_vectors(r1, r2, [1000])
        original_quality = fastq_records(r2, 2)[0][3]
        self.assertNotEqual(original_quality, original_quality[::-1])
        self.assertEqual(records[1]["qual"], original_quality[::-1])
        paths, _ = self.vectors(records)

        # Attempt every owned close and preserve the first cancellation.
        real_bgzf_reader, real_iter_sam = self.api._BgzfReader, self.api._iter_sam
        real_bam_header = self.api._bam_header
        for initial_kind, physical_fault, caller_except, cancellations in (
                ("deadline_exceeded", True, False, {}), ("KeyboardInterrupt", True, False, {}),
                (None, True, False, {}), (None, False, False, {}),
                (None, True, True, {}), ("deadline_exceeded", True, True, {}),
                ("deadline_exceeded", True, False, {"physical": SystemExit, "source": KeyboardInterrupt}),
                (None, True, False, {"native": KeyboardInterrupt, "indexed": SystemExit}),
                ("deadline_exceeded", True, True, {"indexed": SystemExit}),
                (None, True, False, {"source": KeyboardInterrupt}),
                ("KeyboardInterrupt", True, False, {"native": SystemExit})):
            with self.subTest(validation_reader_cleanup=initial_kind, physical_fault=physical_fault,
                              caller_except=caller_except, cancellations=cancellations):
                initiating = (KeyboardInterrupt() if initial_kind == "KeyboardInterrupt"
                              else self.api._Failure(initial_kind) if initial_kind else None)
                faults = {"native": OSError("native close")}
                if physical_fault:
                    faults["physical"] = OSError("physical close")
                faults.update({role: kind(role + " close") for role, kind in cancellations.items()})
                close_attempts, physical_readers, native_readers = [], [], []
                caller_error = LookupError("Constructed unrelated caller exception")
                owned_readers = {}

                class ValidationPhysical:
                    def __init__(reader, raw):
                        reader.raw = raw

                    def __getattr__(reader, name):
                        return getattr(reader.raw, name)

                    def close(reader):
                        close_attempts.append("physical")
                        reader.raw.close()
                        owned_readers.pop(id(reader.raw), None)
                        if "physical" in faults:
                            raise faults["physical"]

                class ValidationNative:
                    def __init__(reader, raw, role):
                        reader.raw, reader.role = raw, role

                    def __iter__(reader):
                        return reader

                    def __next__(reader):
                        return next(reader.raw)

                    def close(reader):
                        close_attempts.append(reader.role)
                        reader.raw.close()
                        owned_readers.pop(id(reader.raw), None)
                        if reader.role in faults:
                            raise faults[reader.role]

                def physical_reader(*args, **kwargs):
                    raw = real_bgzf_reader(*args, **kwargs)
                    physical_readers.append(raw)
                    owned_readers[id(raw)] = raw
                    return ValidationPhysical(raw)

                def native_reader(path, *args, **kwargs):
                    raw = real_iter_sam(path, *args, **kwargs)
                    role = {paths["sam_path"]: "source", paths["indexed_path"]: "indexed",
                            paths["decoded_path"]: "native"}[path]
                    native_readers.append(raw)
                    owned_readers[id(raw)] = raw
                    return ValidationNative(raw, role)

                def validation_header(*args, **kwargs):
                    if initiating is not None:
                        raise initiating
                    return real_bam_header(*args, **kwargs)

                try:
                    with patch.object(self.api, "_BgzfReader", side_effect=physical_reader), \
                            patch.object(self.api, "_iter_sam", side_effect=native_reader), \
                            patch.object(self.api, "_bam_header", side_effect=validation_header):
                        failures = [e for e in (initiating, *(faults.get(role) for role in
                                    ("physical", "native", "indexed", "source"))) if e is not None]
                        expected = next((e for e in failures if isinstance(e, (KeyboardInterrupt, SystemExit))),
                                        failures[0])
                        with self.assertRaises(type(expected)) as caught:
                            if caller_except:
                                try:
                                    raise caller_error
                                except LookupError:
                                    self.validate(snapshot, paths)
                            else:
                                self.validate(snapshot, paths)
                    self.assertIs(caught.exception, expected)
                    if initiating is not None and expected is not initiating:
                        self.assertIs(caught.exception.__cause__, initiating)
                    self.assertEqual(close_attempts, ["physical", "native", "indexed", "source"])
                    self.assertEqual(len(physical_readers), 1)
                    self.assertEqual(len(native_readers), 3)
                    self.assertTrue(physical_readers[0].stream.closed)
                    self.assertTrue(all(raw.gi_frame is None for raw in native_readers))
                    for role, err in faults.items():
                        self.assertIn("_validate_alignment_outputs." + role + ": " + type(err).__name__,
                                      caught.exception.__notes__)
                    self.assertEqual(owned_readers, {})
                    self.assertFalse(getattr(caller_error, "__notes__", []))
                finally:
                    for key, raw in tuple(owned_readers.items()):
                        raw.close()
                        owned_readers.pop(key, None)

        # A constructor failure after _open_read transfers ownership must close
        # that real stream and the native generator acquired before construction.
        constructor_error = self.api._Failure("deadline_exceeded")
        constructor_streams, constructor_fds, constructor_native, constructor_faults = [], [], [], []
        original_open_read, original_fstat = self.api._open_read, self.api.os.fstat

        def capture_constructor_stream(path, *args, **kwargs):
            stream = original_open_read(path, *args, **kwargs)
            if Path(path) == paths["bam_path"]:
                constructor_streams.append(stream)
                constructor_fds.append(stream.fileno())
            return stream

        def fail_constructor_fstat(fd):
            if fd in constructor_fds:
                constructor_faults.append(fd)
                raise constructor_error
            return original_fstat(fd)

        def capture_constructor_native(path, *args, **kwargs):
            stream = real_iter_sam(path, *args, **kwargs)
            if path == paths["decoded_path"]:
                constructor_native.append(stream)
            return stream

        try:
            with patch.object(self.api, "_open_read", side_effect=capture_constructor_stream), \
                    patch.object(self.api.os, "fstat", side_effect=fail_constructor_fstat), \
                    patch.object(self.api, "_iter_sam", side_effect=capture_constructor_native):
                with self.assertRaises(self.api._Failure) as caught:
                    self.validate(snapshot, paths)
            self.assertIs(caught.exception, constructor_error)
            self.assertEqual(len(constructor_streams), 1)
            self.assertEqual(constructor_faults, constructor_fds)
            self.assertTrue(constructor_streams[0].closed)
            self.assertEqual(len(constructor_native), 1)
            self.assertIsNone(constructor_native[0].gi_frame)
            with self.assertRaises(OSError):
                original_fstat(constructor_fds[0])
        finally:
            for stream in constructor_streams:
                if not stream.closed:
                    stream.close()
            for stream in constructor_native:
                if stream.gi_frame is not None:
                    stream.close()

        self.assertTrue(self.validate(snapshot, paths)["orientation_restored_multiplicity_equal_FASTQ"])
        records[1]["qual"] = original_quality
        wrong, _ = self.vectors(records)
        self.failure("primary_accounting_mismatch", lambda: self.validate(snapshot, wrong))

        # CONSTRUCTED_TEST_ONLY: one-base Phred9, reverse mate and identical occurrence counts.
        one, two = make_pair_at([1200], read_length=1)
        def phred_nine(data):
            lines = data.splitlines()
            lines[3] = b"*"
            return b"\n".join(lines) + b"\n"
        one, two = phred_nine(one) * 2, phred_nine(two) * 2
        tiny_snapshot = self.snapshot(one, two)
        tiny_records = record_vectors(one, two, [1200, 1200])
        tiny_paths, _ = self.vectors(tiny_records)
        self.assertEqual(self.validate(tiny_snapshot, tiny_paths)["primary"], 4)
        missing_records = copy.deepcopy(tiny_records)
        for row in missing_records:
            row["qual"] = None
        converted_paths, _ = self.vectors(missing_records)
        sam_before = converted_paths["sam_path"].read_bytes()
        self.api._restore_sam_quality_sentinels(
            tiny_snapshot, contigs=CONTIGS, read_group=RG,
            sam_path=converted_paths["sam_path"], bam_path=converted_paths["bam_path"],
            deadline=time.monotonic() + 30,
        )
        self.assertEqual(converted_paths["sam_path"].read_bytes(), sam_before)
        self.assertEqual(gzip.decompress(converted_paths["bam_path"].read_bytes()),
                         gzip.decompress(tiny_paths["bam_path"].read_bytes()))
        reader = self.api._BgzfReader(converted_paths["bam_path"], time.monotonic() + 30)
        try:
            self.api._bam_header(reader, CONTIGS, RG)
            restored = []
            while (item := self.api._bam_record(reader, CONTIGS)) is not None:
                restored.append(item[0])
            reader.finish()
        finally:
            reader.close()
        self.assertEqual(len(restored), 4)
        self.assertTrue(all(record.quality == b"*" for record in restored))
        self.assertFalse((converted_paths["bam_path"].parent / "alignment-quality.tmp.bam").exists())
        # Missing values for a different source quality must never be substituted.
        plus_one, plus_two = one.replace(b"\n*\n", b"\n+\n"), two.replace(b"\n*\n", b"\n+\n")
        plus_snapshot = self.snapshot(plus_one, plus_two)
        non_phred_paths, _ = self.vectors(missing_records)
        untouched = non_phred_paths["bam_path"].read_bytes()
        self.assertNotEqual(gzip.decompress(untouched),
                            gzip.decompress(converted_paths["bam_path"].read_bytes()))
        self.failure("primary_accounting_mismatch", lambda: self.api._restore_sam_quality_sentinels(
            plus_snapshot, contigs=CONTIGS, read_group=RG,
            sam_path=non_phred_paths["sam_path"], bam_path=non_phred_paths["bam_path"],
            deadline=time.monotonic() + 30,
        ))
        self.assertEqual(non_phred_paths["bam_path"].read_bytes(), untouched)
        self.assertFalse((non_phred_paths["bam_path"].parent / "alignment-quality.tmp.bam").exists())
        # An unexpected BAM value is not covered by native-SAM occurrence proof.
        tampered = copy.deepcopy(missing_records)
        tampered[0]["seq"] = b"C" if tampered[0]["seq"] != b"C" else b"A"
        tampered_paths, _ = self.vectors(tampered)
        tampered_paths["sam_path"].write_bytes(sam_before)
        before = tampered_paths["bam_path"].read_bytes()
        self.failure("primary_accounting_mismatch", lambda: self.api._restore_sam_quality_sentinels(
            tiny_snapshot, contigs=CONTIGS, read_group=RG,
            sam_path=tampered_paths["sam_path"], bam_path=tampered_paths["bam_path"],
            deadline=time.monotonic() + 30,
        ))
        self.assertEqual(tampered_paths["bam_path"].read_bytes(), before)
        self.assertFalse((tampered_paths["bam_path"].parent / "alignment-quality.tmp.bam").exists())


        # Failure while writing a temporary replacement must survive an unlink
        # error, including cancellation and unavailable auxiliary evidence.
        original_physical = self.api._BoundedBgzfWriter._physical
        original_unlink = Path.unlink
        original_private_json = self.api._private_json
        for failure_kind in ("deadline_exceeded", "resource_limit_exceeded",
                             "KeyboardInterrupt", "SystemExit"):
            for log_failure in (None, "OSError", "_Failure", "KeyboardInterrupt"):
                with self.subTest(quality_failure=failure_kind, cleanup_log=log_failure):
                    initiating = (KeyboardInterrupt() if failure_kind == "KeyboardInterrupt"
                                  else SystemExit(9) if failure_kind == "SystemExit"
                                  else self.api._Failure(failure_kind))
                    log_cancellation = KeyboardInterrupt("quality receipt")
                    expected = (log_cancellation if log_failure == "KeyboardInterrupt" and
                                not isinstance(initiating, (KeyboardInterrupt, SystemExit)) else initiating)
                    failed_paths, _ = self.vectors(missing_records)
                    bam_path = failed_paths["bam_path"]
                    original_bam = bam_path.read_bytes()
                    temporary_path = bam_path.parent / "alignment-quality.tmp.bam"
                    cleanup_path = bam_path.parent / "alignment-quality.cleanup.json"
                    physical_writes, cleanup_attempts = [], []

                    def partial_write(writer, value):
                        original_physical(writer, value)
                        physical_writes.append(len(value))
                        raise initiating

                    def denied_unlink(path, *args, **kwargs):
                        if path == temporary_path:
                            raise OSError(30, "Constructed temporary unlink failure")
                        return original_unlink(path, *args, **kwargs)

                    def cleanup_json(path, value, **kwargs):
                        if path == cleanup_path:
                            cleanup_attempts.append(copy.deepcopy(value))
                            if log_failure == "OSError":
                                raise OSError(30, "Constructed receipt write failure")
                            if log_failure == "_Failure":
                                raise self.api._Failure("resource_limit_exceeded")
                            if log_failure == "KeyboardInterrupt":
                                raise log_cancellation
                        return original_private_json(path, value, **kwargs)

                    try:
                        with patch.object(self.api._BoundedBgzfWriter, "_physical", partial_write), \
                                patch.object(Path, "unlink", denied_unlink), \
                                patch.object(self.api, "_private_json", side_effect=cleanup_json):
                            with self.assertRaises(type(expected)) as caught:
                                self.api._restore_sam_quality_sentinels(
                                    tiny_snapshot, contigs=CONTIGS, read_group=RG,
                                    sam_path=failed_paths["sam_path"], bam_path=bam_path,
                                    deadline=time.monotonic() + 30)
                            self.assertIs(caught.exception, expected)
                            if expected is log_cancellation:
                                self.assertIs(expected.__cause__, initiating)
                        self.assertEqual(len(physical_writes), 1)
                        self.assertGreater(physical_writes[0], 0)
                        self.assertTrue(temporary_path.exists())
                        self.assertGreater(temporary_path.stat().st_size, 0)
                        self.assertEqual(bam_path.read_bytes(), original_bam)
                        expected_cleanup = {
                            "status": "FAIL",
                            "operation": "restore_sam_quality_sentinels",
                            "initiating_exception_type": type(initiating).__name__,
                            "initiating_diagnostic": (
                                initiating.code if isinstance(initiating, self.api._Failure) else None),
                            "cleanup_failure": {
                                "stage": "temporary_unlink", "exception_type": "OSError", "errno": 30,
                            },
                            "temporary_name": "alignment-quality.tmp.bam",
                        }
                        self.assertEqual(cleanup_attempts, [expected_cleanup])
                        if log_failure is None:
                            self.assertEqual(json.loads(cleanup_path.read_text()), expected_cleanup)
                        else:
                            self.assertFalse(cleanup_path.exists())
                    finally:
                        temporary_path.unlink(missing_ok=True)


        # Source and temporary-stream exits also preserve a processing cancellation.
        for stage in ("source", "temporary"):
            with self.subTest(quality_stream_exit=stage), ExitStack() as stack:
                paths_with_repairs, _ = self.vectors(missing_records)
                bam = paths_with_repairs["bam_path"]
                temporary = bam.with_name("alignment-quality.tmp.bam")
                first = KeyboardInterrupt(stage)
                closed = []
                if stage == "source":
                    class Source:
                        def __next__(self):
                            return ()

                        def close(self):
                            closed.append(stage)
                            raise OSError(stage)

                    stack.enter_context(patch.object(self.api, "_iter_sam", return_value=Source()))
                    stack.enter_context(patch.object(self.api, "_source_sam_proof", side_effect=first))
                else:
                    original_open = Path.open

                    @contextmanager
                    def failing_exit(raw):
                        try:
                            with raw as output:
                                yield output
                        finally:
                            closed.append(stage)
                            raise OSError(stage)

                    def open_output(path, *args, **kwargs):
                        raw = original_open(path, *args, **kwargs)
                        return failing_exit(raw) if path == temporary else raw

                    stack.enter_context(patch.object(Path, "open", new=open_output))
                    stack.enter_context(patch.object(self.api._BoundedBgzfWriter, "_physical", side_effect=first))
                with self.assertRaises(KeyboardInterrupt) as caught:
                    self.api._restore_sam_quality_sentinels(tiny_snapshot, contigs=CONTIGS, read_group=RG,
                        sam_path=paths_with_repairs["sam_path"], bam_path=bam, deadline=time.monotonic()+30)
                self.assertIs(caught.exception, first)
                self.assertEqual(closed, [stage])
                self.assertFalse(temporary.exists())

        # A reader-close failure cannot skip temporary unlink or replace an
        # active processing/cancellation failure. Close-only failure stays fatal.
        original_reader_close = self.api._BgzfReader.close
        for initial_kind, cancel_at in (("deadline_exceeded", None), ("KeyboardInterrupt", None), (None, None),
                                        ("deadline_exceeded", "reader"), ("deadline_exceeded", "unlink"),
                                        ("KeyboardInterrupt", "unlink"), (None, "unlink")):
            with self.subTest(quality_reader_close=initial_kind, cancellation=cancel_at):
                initiating = (KeyboardInterrupt() if initial_kind == "KeyboardInterrupt"
                              else self.api._Failure(initial_kind) if initial_kind else None)
                close_failure = OSError(5, "Constructed physical reader close failure")
                cancellation = SystemExit("quality " + str(cancel_at))
                failed_paths, _ = self.vectors(missing_records)
                bam_path = failed_paths["bam_path"]
                original_bam = bam_path.read_bytes()
                temporary_path = bam_path.parent / "alignment-quality.tmp.bam"
                close_attempts, unlink_attempts = [], []

                def fail_reader_close(reader):
                    original_reader_close(reader)
                    close_attempts.append(reader)
                    raise cancellation if cancel_at == "reader" else close_failure

                def observe_unlink(path, *args, **kwargs):
                    if path == temporary_path:
                        unlink_attempts.append(path.name)
                        if cancel_at in ("reader", "unlink"):
                            original_unlink(path, *args, **kwargs)
                            raise cancellation if cancel_at == "unlink" else KeyboardInterrupt("later unlink")
                    return original_unlink(path, *args, **kwargs)

                def initiating_write(writer, value):
                    original_physical(writer, value)
                    raise initiating

                try:
                    with ExitStack() as stack:
                        stack.enter_context(patch.object(self.api._BgzfReader, "close", fail_reader_close))
                        stack.enter_context(patch.object(Path, "unlink", observe_unlink))
                        if initiating is not None:
                            stack.enter_context(patch.object(
                                self.api._BoundedBgzfWriter, "_physical", initiating_write))
                        expected = (initiating if isinstance(initiating, KeyboardInterrupt) else
                                    cancellation if cancel_at else initiating if initiating is not None else close_failure)
                        with self.assertRaises(type(expected)) as caught:
                            self.api._restore_sam_quality_sentinels(
                                tiny_snapshot, contigs=CONTIGS, read_group=RG,
                                sam_path=failed_paths["sam_path"], bam_path=bam_path,
                                deadline=time.monotonic() + 30)
                        self.assertIs(caught.exception, expected)
                        if expected is cancellation and initiating is not None:
                            self.assertIs(expected.__cause__, initiating)
                    self.assertEqual(len(close_attempts), 1)
                    self.assertEqual(unlink_attempts, ["alignment-quality.tmp.bam"])
                    self.assertFalse(temporary_path.exists())
                    if initiating is not None:
                        self.assertEqual(bam_path.read_bytes(), original_bam)
                finally:
                    temporary_path.unlink(missing_ok=True)

    def test_t13b_constructed_secondary_and_hard_clipped_supplementary(self):

        class CigarWithoutSlices(tuple):
            def __getitem__(self, index):
                if isinstance(index, slice):
                    raise AssertionError("clip validation copied part of the CIGAR")
                return super().__getitem__(index)

        for runs, valid in (("HSM", True), ("MSH", True), ("SMS", True),
                            ("MSM", False), ("HMSMH", False)):
            with self.subTest(clip_positions=runs):
                cigar = CigarWithoutSlices((1, op) for op in runs)
                record = self.api._Record(b"unit", 65, 0, 0, 60, cigar, -1, -1, 0, None, None, ())
                if valid:
                    self.assertIs(self.api._check_record(record, CONTIGS), record)
                else:
                    self.failure("malformed_output", lambda: self.api._check_record(record, CONTIGS))

        # Reject query overflow during token consumption, before retaining the run.
        maximum_read = self.api.MAX_READ_BASES
        self.assertEqual(maximum_read, 1000)
        self.assertEqual(self.api._cigar_ops(str(maximum_read).encode() + b"M"),
                         ((maximum_read, "M"),))
        self.failure("record_out_of_bounds",
                     lambda: self.api._cigar_ops(b"1M" * (maximum_read + 1)))
        for query_operation in (b"I", b"S", b"=", b"X"):
            with self.subTest(cigar_query_overflow=query_operation):
                self.failure("record_out_of_bounds", lambda op=query_operation: self.api._cigar_ops(
                    str(maximum_read).encode() + b"M1" + op))
        self.assertEqual(self.api._cigar_ops(b"*"), ())

        # Non-query runs retain the same cutoff and cannot postpone all checks.
        parser_clock = [100.0]
        parser_cutoff = 101.0
        integer_calls = []
        real_integer = self.api._integer

        def expire_during_cigar(*args, **kwargs):
            integer_calls.append(args[0])
            if len(integer_calls) == 32:
                parser_clock[0] = parser_cutoff + 1
            return real_integer(*args, **kwargs)

        with patch.object(self.api, "time", SimpleNamespace(monotonic=lambda: parser_clock[0])), \
                patch.object(self.api, "_integer", side_effect=expire_during_cigar):
            self.failure("deadline_exceeded", lambda: self.api._cigar_ops(
                b"1H" * 4096, deadline=parser_cutoff))
        self.assertGreaterEqual(len(integer_calls), 32)
        self.assertLess(len(integer_calls), 4096)

        left, right = fixture_pair()
        r1 = b"\n".join(left.split(b"\n")[:4]) + b"\n"
        r2 = b"\n".join(right.split(b"\n")[:4]) + b"\n"
        snapshot = self.snapshot(r1, r2)
        records = record_vectors(r1, r2)
        secondary = copy.deepcopy(records[0])
        secondary["flag"] |= 256
        secondary["qual"] = None
        secondary["tags"].append(("ZZ", "B", ("i", [1, -2, 3])))
        supplementary = copy.deepcopy(records[1])
        supplementary["flag"] |= 2048
        supplementary["pos"] += 70
        supplementary["cigar"] = [(70, "H"), (80, "M")]
        supplementary["seq"] = supplementary["seq"][70:]
        supplementary["qual"] = supplementary["qual"][70:]
        both = copy.deepcopy(secondary)
        both["flag"] |= 2048
        records = [records[0], secondary, both, records[1], supplementary]
        paths, _ = self.vectors(records)
        stream_cutoff = time.monotonic() + 30
        with patch.object(self.api, "_cigar_ops", wraps=self.api._cigar_ops) as parsed_cigars:
            list(self.api._iter_sam(paths["sam_path"], CONTIGS, RG, stream_cutoff))
        self.assertTrue(parsed_cigars.call_args_list)
        self.assertTrue(all(call.kwargs.get("deadline") == stream_cutoff
                            for call in parsed_cigars.call_args_list))
        accounting = self.validate(snapshot, paths)
        self.assertEqual(accounting["primary"], 2)
        self.assertEqual(accounting["secondary"], 2)
        self.assertEqual(accounting["supplementary"], 2)
        self.assertEqual(accounting["secondary_and_supplementary"], 1)
        self.assertEqual(accounting["nonprimary_union"], 3)
        self.assertEqual(accounting["records"], 5)
        with self.subTest(supplementary_quality="missing"):
            missing_quality = copy.deepcopy(records)
            missing_quality[-1]["qual"] = None
            missing_paths, _ = self.vectors(missing_quality)
            self.failure("secondary_supplementary_accounting_mismatch",
                         lambda: self.validate(snapshot, missing_paths))
        # Present SEQ must match the clipped and oriented source.
        first = supplementary["seq"][0:1]
        supplementary["seq"] = (b"A" if first != b"A" else b"C") + supplementary["seq"][1:]
        malformed, _ = self.vectors(records)
        self.failure("secondary_supplementary_accounting_mismatch",
                     lambda: self.validate(snapshot, malformed))

        # CONSTRUCTED_TEST_ONLY: a longer reverse read can emit a one-base supplementary QUAL.
        supplementary["seq"] = records[3]["seq"][70:]
        original = fastq_records(r2, 2)[0]
        source_index = original[3].index(b"*")
        left_clip = len(original[2]) - 1 - source_index
        right_clip = len(original[2]) - left_clip - 1
        solitary = copy.deepcopy(records[3])
        solitary["flag"] |= 2048
        solitary["pos"] += 91
        solitary["cigar"] = ([(left_clip, "H")] if left_clip else []) + [(1, "M")]
        solitary["cigar"] += [(right_clip, "H")] if right_clip else []
        solitary["seq"] = solitary["seq"][left_clip:left_clip + 1]
        solitary["qual"] = b"*"
        clipped_records = records + [solitary]
        clipped_paths, _ = self.vectors(clipped_records)
        self.assertEqual(self.validate(snapshot, clipped_paths)["supplementary"], 3)
        converted = copy.deepcopy(clipped_records)
        converted[-1]["qual"] = None
        converted_paths, _ = self.vectors(converted)
        original_sam = converted_paths["sam_path"].read_bytes()
        self.api._restore_sam_quality_sentinels(
            snapshot, contigs=CONTIGS, read_group=RG, sam_path=converted_paths["sam_path"],
            bam_path=converted_paths["bam_path"], deadline=time.monotonic() + 30,
        )
        self.assertEqual(converted_paths["sam_path"].read_bytes(), original_sam)
        self.assertEqual(gzip.decompress(converted_paths["bam_path"].read_bytes()),
                         gzip.decompress(clipped_paths["bam_path"].read_bytes()))
        reader = self.api._BgzfReader(converted_paths["bam_path"], time.monotonic() + 30)
        try:
            self.api._bam_header(reader, CONTIGS, RG)
            decoded = []
            while (item := self.api._bam_record(reader, CONTIGS)) is not None:
                decoded.append(item[0])
            reader.finish()
        finally:
            reader.close()
        recovered = [row for row in decoded if row.flag & 2048 and row.sequence is not None
                     and len(row.sequence) == 1]
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0].quality, b"*")
        omitted = [row for row in decoded if row.flag & 2048 and row.sequence is not None
                   and len(row.sequence) == 80]
        self.assertEqual(len(omitted), 1)
        self.assertEqual(omitted[0].quality, records[3]["qual"][70:])
        secondary_omissions = [row for row in decoded if row.flag & 256]
        self.assertEqual(len(secondary_omissions), 2)
        self.assertTrue(all(row.quality is None for row in secondary_omissions))
        with self.subTest(solitary_quality="missing_non_sentinel"):
            other_index = next(i for i, value in enumerate(original[3]) if value != ord("*"))
            other_left = len(original[2]) - 1 - other_index
            other_right = len(original[2]) - other_left - 1
            absent = copy.deepcopy(solitary)
            absent["cigar"] = ([(other_left, "H")] if other_left else []) + [(1, "M")]
            absent["cigar"] += [(other_right, "H")] if other_right else []
            absent["seq"] = records[3]["seq"][other_left:other_left + 1]
            absent["qual"] = None
            absent_paths, _ = self.vectors(records + [absent])
            self.failure("secondary_supplementary_accounting_mismatch",
                         lambda: self.validate(snapshot, absent_paths))

        # CONSTRUCTED_TEST_ONLY: repeated QNAMEs must not cause one candidate
        # scan for every nonprimary record. One complete preindex pass remains
        # permitted; the exact source-occurrence proof is never replaced.
        class CountedCandidates:
            def __init__(self, values):
                self.values, self.visits = values, 0

            def __len__(self):
                return len(self.values)

            def __getitem__(self, index):
                value = self.values[index]
                self.visits += len(value) if isinstance(index, slice) else 1
                return value

            def __iter__(self):
                for index in range(len(self)):
                    yield self[index]

        alias_streams = []
        for data in (left, right):
            lines = data.splitlines()[:16]
            first_name = lines[0].split(b" ", 1)[0]
            for index in range(0, len(lines), 4):
                lines[index] = first_name + b" " + lines[index].split(b" ", 1)[1]
            alias_streams.append(b"\n".join(lines) + b"\n")
        alias_snapshot = self.snapshot(*alias_streams)
        self.assertEqual(alias_snapshot.pair_count, 4)
        self.assertEqual(len(alias_snapshot.source_reads), 2)
        self.assertTrue(all(len(values) == 4 for values in alias_snapshot.source_reads.values()))
        observed_candidates = {
            key: CountedCandidates(values) for key, values in alias_snapshot.source_reads.items()
        }
        alias_snapshot.source_reads = observed_candidates
        alias_primary = record_vectors(*alias_streams)
        self.assertNotEqual(alias_primary[0]["seq"], alias_primary[2]["seq"])
        alias_records = []
        for index in range(0, len(alias_primary), 2):
            first, second = alias_primary[index:index + 2]
            present = copy.deepcopy(first)
            present["flag"] |= 256
            present["qual"] = None
            omitted = copy.deepcopy(present)
            omitted["seq"] = b""
            clipped = copy.deepcopy(second)
            clipped["flag"] |= 2048
            clipped["pos"] += 70
            clipped["cigar"] = [(70, "H"), (len(second["seq"]) - 70, "M")]
            clipped["seq"] = clipped["seq"][70:]
            clipped["qual"] = clipped["qual"][70:]
            alias_records.extend((first, present, omitted, second, clipped))

        def validate_alias(paths):
            for values in observed_candidates.values():
                values.visits = 0
            try:
                return self.validate(alias_snapshot, paths)
            finally:
                for values in observed_candidates.values():
                    self.assertLessEqual(values.visits, len(values))

        alias_paths, _ = self.vectors(alias_records)
        alias_accounting = validate_alias(alias_paths)
        self.assertEqual(alias_accounting["pairs"], 4)
        self.assertEqual(alias_accounting["primary"], 8)
        self.assertEqual(alias_accounting["secondary"], 8)
        self.assertEqual(alias_accounting["supplementary"], 4)
        self.assertEqual(alias_accounting["nonprimary_union"], 12)
        self.assertEqual(alias_accounting["records"], 20)
        self.assertTrue(alias_accounting["orientation_restored_multiplicity_equal_FASTQ"])
        source_sam = alias_paths["sam_path"].read_bytes()

        # Another occurrence has the same QNAME but different source bytes.
        wrong_source = copy.deepcopy(alias_records)
        wrong_source[1]["seq"] = alias_primary[2]["seq"]
        wrong_source_paths, _ = self.vectors(wrong_source)
        self.failure("secondary_supplementary_accounting_mismatch",
                     lambda: validate_alias(wrong_source_paths))

        wrong_group = copy.deepcopy(alias_records)
        wrong_group[1]["tags"] = [
            ("RG", "Z", "synthetic:unmatched-rg") if tag[0] == "RG" else tag
            for tag in wrong_group[1]["tags"]
        ]
        duplicate_nonprimary = copy.deepcopy(alias_records)
        duplicate_nonprimary.insert(1, copy.deepcopy(alias_records[1]))
        for label, altered, code in (
            ("wrong_source", wrong_source, "secondary_supplementary_accounting_mismatch"),
            ("wrong_read_group", wrong_group, "header_reference_mismatch"),
            ("extra_nonprimary_occurrence", duplicate_nonprimary, "primary_accounting_mismatch"),
        ):
            with self.subTest(physical_bam_accounting=label):
                altered_paths, _ = self.vectors(altered)
                # Keep the proven native SAM unchanged while physical BAM,
                # independent decoded SAM and indexed retrieval agree.
                altered_paths["sam_path"].write_bytes(source_sam)
                self.failure(code, lambda: validate_alias(altered_paths))


        # A malformed digit-only CIGAR must be refused within a bounded isolated
        # observation. The child cannot leave the old unanchored search running.
        cigar_code = r"""
import importlib
import json
import sys
sys.path.insert(0, sys.argv[1])
api = importlib.import_module("omnigenis.capabilities.paired_read_alignment")
diagnostic = None
try:
    api._cigar_ops(b"1" * (256 * 1024))
except api._Failure as error:
    diagnostic = error.code
print(json.dumps({"diagnostic": diagnostic}, sort_keys=True))
"""
        try:
            cigar_run = self.api.subprocess.run(
                [sys.executable, "-I", "-B", "-c", cigar_code, str(ROOT)],
                capture_output=True, text=True, timeout=5, check=False)
        except self.api.subprocess.TimeoutExpired:
            self.fail("Malformed CIGAR did not refuse within the bounded isolated observation")
        self.assertEqual(cigar_run.returncode, 0, cigar_run.stderr)
        self.assertEqual(json.loads(cigar_run.stdout), {"diagnostic": "malformed_output"})


    def test_bam_inline_cigar_admission_precedes_decoding(self):
        # Independently encoded one-base records retain padding operations
        # without introducing a larger query or reference span.
        row = {"qname": b"unit", "flag": 99, "ref": 0, "pos": 10,
               "mapq": 60, "next_ref": 0, "next_pos": 20, "tlen": 11,
               "seq": b"A", "qual": b"!", "tags": []}

        class EncodedRecord:
            def __init__(reader, raw):
                reader.raw, reader.pos = raw, 0

            def read(reader, size, *, at_eof=False):
                start = reader.pos
                reader.pos += size
                return reader.raw[start:reader.pos]

        real_u32 = self.api._BinaryReader.u32
        decoded = []
        clock = [100.0]
        expire_after = [None]

        def observe_u32(reader):
            result = real_u32(reader)
            decoded.append(result)
            if len(decoded) == expire_after[0]:
                clock[0] = 101.0
            return result

        def parse(raw, *, deadline=101.0):
            return self.api._bam_record(EncodedRecord(raw), CONTIGS, deadline=deadline)

        for count, headroom in ((1, 1), (257, 4096), (65535, 1024**2)):
            expected = ((1, "M"),) + ((1, "P"),) * (count - 1)
            raw = bam_record({**row, "cigar": expected})
            with self.subTest(inline_cigar_count=count):
                decoded.clear()
                with patch.object(self.api._BinaryReader, "u32", new=observe_u32), \
                        patch.object(self.api, "time", SimpleNamespace(monotonic=lambda: clock[0])), \
                        patch.object(self.api, "_rss", return_value=self.api.MAX_PARENT_RSS - headroom):
                    self.failure("resource_limit_exceeded", lambda: parse(raw))
                self.assertEqual(decoded, [], "Decoded CIGAR before admitting its allocation")
                with patch.object(self.api, "time", SimpleNamespace(monotonic=lambda: clock[0])):
                    record, _ = parse(raw)
                self.assertEqual(record.cigar, expected)
                self.assertEqual((record.sequence, record.quality), (b"A", b"!"))

        # Declared inline bytes must exist before budget admission or decoding;
        # a malformed operation remains distinct from a truncated CIGAR array.
        valid = bam_record({**row, "cigar": [(1, "M")]})
        truncated = bytearray(valid)
        struct.pack_into("<H", truncated, 4 + 12, 300)
        malformed = bytearray(valid)
        struct.pack_into("<I", malformed, 4 + 32 + len(row["qname"]) + 1, 0)
        for label, raw, expected, reads in (
                ("truncated", bytes(truncated), "truncated_output", 0),
                ("malformed", bytes(malformed), "malformed_output", 1)):
            with self.subTest(inline_cigar_structure=label):
                decoded.clear()
                with patch.object(self.api._BinaryReader, "u32", new=observe_u32), \
                        patch.object(self.api, "time", SimpleNamespace(monotonic=lambda: clock[0])):
                    self.failure(expected, lambda: parse(raw))
                self.assertEqual(len(decoded), reads)

        # Admission and periodic sampling use the caller's active deadline.
        # The retained operation list must also fit before tuple conversion.
        count = 2050
        raw = bam_record({**row, "cigar": [(1, "M")] + [(1, "P")] * (count - 1)})
        for boundary, completed, diagnostic in (
                ("expired", 0, "deadline_exceeded"),
                ("deadline_during_decode", 1024, "deadline_exceeded"),
                ("rss_during_decode", 1024, "resource_limit_exceeded"),
                ("tuple_headroom", count, "resource_limit_exceeded")):
            with self.subTest(inline_cigar_boundary=boundary):
                decoded.clear()
                clock[0] = 101.0 if boundary == "expired" else 100.0
                expire_after[0] = completed if boundary == "deadline_during_decode" else None

                def rss():
                    if boundary == "rss_during_decode" and len(decoded) >= completed:
                        return self.api.MAX_PARENT_RSS + 1
                    if boundary == "tuple_headroom" and len(decoded) >= completed:
                        return self.api.MAX_PARENT_RSS - 1
                    return 0

                with patch.object(self.api._BinaryReader, "u32", new=observe_u32), \
                        patch.object(self.api, "time", SimpleNamespace(monotonic=lambda: clock[0])), \
                        patch.object(self.api, "_rss", side_effect=rss):
                    self.failure(diagnostic, lambda: parse(raw))
                self.assertEqual(len(decoded), completed)


    def test_t14a_owned_child_memory_exhaustion_refuses(self):
        # A long optional field can span buffers even with a one-base read.
        source = self.work / "line-admission.sam"
        destination = self.work / "normalized-line.sam"
        line = b"unit\t77\t*\t0\t0\t*\t*\t0\t0\tA\t!\tZx:Z:" + b"x" * 73728 + b"\n"
        original = header(coordinate=False) + line
        source.write_bytes(original)
        deadline = time.monotonic() + 30
        headroom = 49152
        for normalize in (False, True):
            with self.subTest(sam_line_acquisition=normalize), source.open("rb") as stream, \
                    patch.object(os, "pread", wraps=os.pread) as pread, \
                    patch.object(self.api, "_open_read", return_value=stream), \
                    patch.object(self.api, "_rss", return_value=self.api.MAX_PARENT_RSS - headroom):
                if normalize:
                    self.failure("resource_limit_exceeded", lambda: self.api._normalize_sam_header(
                        source, destination, contigs=CONTIGS, read_group=RG, deadline=deadline))
                else:
                    records = self.api._iter_sam(source, CONTIGS, RG, deadline)
                    try:
                        self.failure("resource_limit_exceeded", lambda: next(records))
                    finally:
                        records.close()
                self.assertTrue(pread.called)
                self.assertTrue(all(0 < call.args[1] <= headroom for call in pread.call_args_list))
        destination.unlink()
        self.api._normalize_sam_header(source, destination, contigs=CONTIGS, read_group=RG, deadline=deadline)
        self.assertEqual(destination.read_bytes(), original)
        parsed = list(self.api._iter_sam(source, CONTIGS, RG, deadline))
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[1].tags, (("Zx", "Z", "x" * 73728),))

        # Unmapped reads have no CIGAR allocation that could mask a tag-field refusal.
        prefix = b"unit\t69\t*\t0\t0\t*\t*\t0\t0\tA\t!"
        optional = b"Za:Z:" + b"x" * 2048
        line = prefix + b"\t" + optional + b"\tZb:i:-2"
        class ObservedLine(bytes):
            def split(self, sep=None, maxsplit=-1):
                if sep == b"\t" and maxsplit < 0:
                    raise AssertionError("SAM parser split all optional fields at once")
                return super().split(sep, maxsplit)

        with self.subTest(sam_field_budget="bounded_split"):
            value = self.api._parse_sam_record(ObservedLine(line), (), {})
            self.assertEqual(value.tags, (("Za", "Z", "x" * 2048), ("Zb", "i", -2)))
        with self.subTest(sam_field_budget="before_value_copy"), \
                patch.object(self.api, "_rss", return_value=self.api.MAX_PARENT_RSS - 1536):
            self.failure("resource_limit_exceeded", lambda: self.api._parse_sam_record(line, (), {}))
        tags = [f"A{letter}:i:2".encode("ascii") for letter in "abcdefghijklmnop"]
        tagged = prefix + b"\t" + b"\t".join(reversed(tags))
        self.assertEqual(len(self.api._parse_sam_record(tagged, (), {}).tags), len(tags))
        with patch.object(self.api, "_rss", return_value=self.api.MAX_PARENT_RSS - 2048):
            self.failure("resource_limit_exceeded", lambda: self.api._parse_sam_record(tagged, (), {}))
        for suffix in (b"\t", b"\tZb:i:1\tZb:i:2"):
            self.failure("malformed_output", lambda: self.api._parse_sam_record(prefix + suffix, (), {}))

        # The declared record fits. The decoded auxiliary payload exceeds the
        # remaining adapter RSS allowance by one byte in either input format.
        page = os.sysconf("SC_PAGE_SIZE")
        tag_value = b"AF" * (page // 2)
        copies = []
        class ObservedStringTag(bytes):
            def __getitem__(self, key):
                if key == slice(3, 3 + len(tag_value)):
                    copies.append(key)
                return super().__getitem__(key)

        for kind in ("Z", "H"):
            raw = ObservedStringTag(b"Za" + kind.encode() + tag_value + b"\0")
            required = sum((sys.getsizeof(obj) + page - 1) // page * page
                           for obj in (tag_value, tag_value.decode("ascii")))
            with self.subTest(bam_string=kind):
                copies.clear()
                with patch.object(self.api, "_rss", return_value=self.api.MAX_PARENT_RSS - required + 1):
                    self.failure("resource_limit_exceeded", lambda: self.api._bam_tags(raw))
                self.assertEqual(copies, [])
                with patch.object(self.api, "_rss", return_value=self.api.MAX_PARENT_RSS - required):
                    self.assertEqual(self.api._bam_tags(raw), (("Za", kind, tag_value.decode("ascii")),))
                self.assertEqual(len(copies), 1)

        for subtype, fmt, items in (("i", "i", [2, -1, 2]), ("f", "f", [0.25, -0.0, 0.25])):
            packed = struct.pack("<3" + fmt, *items)
            sam = ("Za:B:" + subtype + "," + ",".join(map(str, items))).encode()
            bam = b"ZaB" + subtype.encode() + struct.pack("<I", len(items)) + packed
            for decoder, raw in ((self.api._sam_tags, [sam]), (self.api._bam_tags, bam)):
                with self.subTest(auxiliary=subtype, decoder=decoder.__name__):
                    with patch.object(self.api, "_rss", return_value=self.api.MAX_PARENT_RSS - len(packed) + 1):
                        self.failure("resource_limit_exceeded", lambda: decoder(raw))
                    self.assertEqual(decoder(raw), (("Za", "B", (subtype, packed)),))

        # Padding consumes no query bases but every retained operation uses memory.
        raw = b"1M" + b"1P" * 256
        expected = ((1, "M"),) + ((1, "P"),) * 256
        self.assertEqual(self.api._cigar_ops(raw), expected)
        original_integer = self.api._integer
        for completed_ops, headroom in ((0, 1), (0, 8192), (256, 1),
                                        (len(expected), sys.getsizeof(expected) - 1)):
            with self.subTest(cigar_memory_after=completed_ops, headroom=headroom):
                parsed = 0

                def parse_length(*args, **kwargs):
                    nonlocal parsed
                    parsed += 1
                    return original_integer(*args, **kwargs)

                def rss():
                    return self.api.MAX_PARENT_RSS - headroom if parsed >= completed_ops else 0

                with patch.object(self.api, "_rss", side_effect=rss), \
                        patch.object(self.api, "_integer", side_effect=parse_length):
                    self.failure("resource_limit_exceeded", lambda: self.api._cigar_ops(raw))
                self.assertEqual(parsed, completed_ops)

        # Resource sampling reads usage only after establishing group ownership.
        owned_pid, unrelated_pid, vanished_pid, pgid = 41001, 41002, 41003, 41000
        fields = ["S"] + ["0"] * 12
        fields[1], fields[2], fields[11], fields[12] = "1", str(pgid), "20", "30"
        owned_stat = f"{owned_pid} (unit child) " + " ".join(fields)
        for mode in ("unrelated_unreadable", "owned_stat_unreadable",
                     "owned_rss_unreadable", "disappeared"):
            with self.subTest(process_observation=mode):
                reads, rss_queries, ownership_queries = [], [], []

                def group_of(pid):
                    ownership_queries.append(pid)
                    if pid == vanished_pid:
                        raise ProcessLookupError("Constructed disappeared process")
                    self.assertIn(pid, (owned_pid, unrelated_pid))
                    return pgid if pid == owned_pid else pgid + 1

                def process_stat(path, *args, **kwargs):
                    reads.append(str(path))
                    if str(path) == f"/proc/{unrelated_pid}/stat":
                        raise PermissionError("Constructed unrelated unreadable process")
                    self.assertEqual(str(path), f"/proc/{owned_pid}/stat")
                    if mode == "owned_stat_unreadable":
                        raise PermissionError("Constructed owned stat refusal")
                    if mode == "disappeared":
                        raise FileNotFoundError("Constructed owned process disappearance")
                    return owned_stat

                def process_rss(pid):
                    rss_queries.append(pid)
                    self.assertEqual(pid, owned_pid)
                    if mode == "owned_rss_unreadable":
                        raise PermissionError("Constructed owned RSS refusal")
                    return 4096

                names = ([str(unrelated_pid), str(vanished_pid), str(owned_pid), "self"]
                         if mode == "unrelated_unreadable" else [str(owned_pid)])
                with patch.object(self.api.os, "listdir", return_value=names), \
                        patch.object(self.api.os, "getpgid", side_effect=group_of), \
                        patch.object(self.api.os, "sysconf", return_value=100), \
                        patch.object(Path, "read_text", new=process_stat), \
                        patch.object(self.api, "_rss", side_effect=process_rss):
                    if mode.startswith("owned_"):
                        with self.assertRaises(PermissionError):
                            self.api._group_usage(pgid)
                    else:
                        observed = self.api._group_usage(pgid)
                        self.assertEqual(observed, (0, 0.0, []) if mode == "disappeared"
                                         else (4096, 0.5, [owned_pid]))
                self.assertEqual(reads, [f"/proc/{owned_pid}/stat"])
                self.assertIn(owned_pid, ownership_queries)
                self.assertEqual(rss_queries, [] if mode in ("owned_stat_unreadable", "disappeared")
                                 else [owned_pid])

        transient = self.work / "transient-sort-files"
        transient.mkdir()
        (transient / "retained").write_bytes(b"abc")
        # os.walk may have listed a spill file that sort has already removed.
        with patch.object(self.api.os, "walk", return_value=[(str(transient), [], ["gone.tmp", "retained"])]):
            self.assertEqual(self.api._owned_size(transient), 3)
        (transient / "link").symlink_to(transient / "retained")
        self.failure("resource_limit_exceeded", lambda: self.api._owned_size(transient))

        # A visible cgroup namespace root may hide a tighter ancestor.
        # Private filesystem trees model that boundary without changing cgroups.
        hierarchy = self.work / "cgroup-tree"
        hierarchy.mkdir()
        (hierarchy / "cgroup.controllers").write_text("memory\n")
        mount_line = f"1 0 0:1 / {hierarchy} rw - cgroup2 cgroup rw\n"
        proc_values = {
            "/proc/self/cgroup": "0::/\n",
            "/proc/self/mountinfo": mount_line,
            "/proc/meminfo": "MemAvailable: 134217728 kB\n",
        }
        original_read = Path.read_text

        def hierarchy_read(path, *args, **kwargs):
            value = proc_values.get(str(path))
            if isinstance(value, BaseException):
                raise value
            return original_read(path, *args, **kwargs) if value is None else value

        with patch.object(Path, "read_text", new=hierarchy_read):
            for name, value in (("cgroup.type", "domain"), ("memory.max", "max"), ("memory.current", "0")):
                (hierarchy / name).write_text(value)
            self.failure("resource_unavailable", self.api._cgroup_memory_headroom)
            for name in ("cgroup.type", "memory.max", "memory.current"):
                (hierarchy / name).unlink()
            self.assertEqual(self.api._cgroup_memory_headroom(), [])
            proc_values["/proc/self/mountinfo"] = mount_line + mount_line.replace("1 0 ", "2 0 ", 1)
            self.failure("resource_unavailable", self.api._cgroup_memory_headroom)
            proc_values["/proc/self/mountinfo"] = mount_line.replace("0:1 / ", "0:1 /parent ", 1)
            proc_values["/proc/self/cgroup"] = "0::/parent\n"
            self.failure("resource_unavailable", self.api._cgroup_memory_headroom)
            proc_values["/proc/self/mountinfo"] = mount_line
            proc_values["/proc/self/cgroup"] = "0::/\n"
            proc_values[str(hierarchy / "cgroup.controllers")] = PermissionError("Constructed unreadable hierarchy")
            self.failure("resource_unavailable", self.api._cgroup_memory_headroom)
            del proc_values[str(hierarchy / "cgroup.controllers")]

            parent, leaf = hierarchy / "parent", hierarchy / "parent" / "leaf"
            leaf.mkdir(parents=True)
            for directory in (parent, leaf):
                (directory / "cgroup.controllers").write_text("memory\n")
                (directory / "cgroup.type").write_text("domain\n")
                (directory / "memory.current").write_text("128\n")
                (directory / "memory.max").write_text("max\n")
                (directory / "cgroup.subtree_control").write_text("memory\n")
            profiles = self.api._load_profiles()
            budget = profiles["alignment"]["resource_budget"]
            threshold = budget["min_mem_available_bytes"]
            (parent / "memory.max").write_text(str(threshold + 128))
            proc_values["/proc/self/cgroup"] = "0::/parent/leaf\n"
            self.assertEqual(self.api._cgroup_memory_headroom(), [threshold])
            capacity_work = self.work / "capacity-only"
            capacity_work.mkdir()
            disk = self.api.shutil.disk_usage(capacity_work)._replace(free=budget["min_disk_free_bytes"])
            with patch.object(self.api.shutil, "disk_usage", return_value=disk):
                self.api._capacity(capacity_work, profiles)
                (parent / "memory.max").write_text(str(threshold + 127))
                self.failure("resource_unavailable", lambda: self.api._capacity(capacity_work, profiles))

    @unittest.skipUnless(os.environ.get("OMNIGENIS_QUALIFY_PINNED_RUNTIME") == "1",
                         "Pinned-runtime qualification NOT_RUN; set OMNIGENIS_QUALIFY_PINNED_RUNTIME=1")
    def test_t14a_pinned_runtime_memory_qualification(self):
        command = "import time;data=bytearray(96*1024*1024);print(len(data),flush=True);time.sleep(8)"
        self.failure("resource_limit_exceeded",
                     lambda: self.run_small(command, self.small_limits(rss=64 * 1024**2, wall=5)))

    @unittest.skipUnless(os.environ.get("OMNIGENIS_QUALIFY_PINNED_RUNTIME") == "1",
                         "Pinned-runtime qualification NOT_RUN; set OMNIGENIS_QUALIFY_PINNED_RUNTIME=1")
    def test_t14b_owned_child_deadline_kills_and_reaps(self):
        # Keep T14b as one qualification, including every constructed baseline.
        self._exercise_t14b_deadline_cleanup(qualify_pinned_runtime=True)

    def _exercise_t14b_deadline_cleanup(self, *, qualify_pinned_runtime):
        importlib.import_module("queue")

        # EOF on the exec-status channel is not a bootstrap acknowledgement.
        # These pipe controls run without the operator-installed native library.
        for acknowledgement, wanted in (("eof", "native_execution_failed"),
                                        ("malformed", "native_execution_failed"),
                                        ("held", "deadline_exceeded"), ("ready", None)):
            with self.subTest(bootstrap_acknowledgement=acknowledgement), ExitStack() as owner:
                exec_r, exec_w = os.pipe()
                os.close(exec_w)
                status = owner.enter_context(os.fdopen(exec_r, "rb", buffering=0))
                ready_r, ready_w = os.pipe()
                ready = owner.enter_context(os.fdopen(ready_r, "rb", buffering=0))
                ready_writer = owner.enter_context(os.fdopen(ready_w, "wb", buffering=0))
                if acknowledgement in ("ready", "malformed"):
                    ready_writer.write(b"R" if acknowledgement == "ready" else b"X")
                if acknowledgement != "held":
                    ready_writer.close()
                gate_r, gate_w = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
                owner.callback(os.close, gate_r)
                grant_owner = owner.enter_context(ExitStack())
                grant_owner.callback(os.close, gate_w)
                child = self.api._NativeChild(os.getpid(), io.BytesIO(), io.BytesIO(), status,
                                              ExitStack(), owner, gate_w, grant_owner)
                child.ready_status = ready
                child.signal_pin = os.pidfd_open(os.getpid())
                owner.callback(os.close, child.signal_pin)
                if wanted is not None:
                    self.failure(wanted, lambda: child.await_exec(time.monotonic() + 0.1))
                    with self.assertRaises(BlockingIOError):
                        os.read(gate_r, 1)
                else:
                    self.failure("native_execution_failed", lambda: child.authorize_start(
                        child.signal_pin, time.monotonic() + 1))
                    with self.assertRaises(BlockingIOError):
                        os.read(gate_r, 1)
                    child.await_exec(time.monotonic() + 1)
                    child.authorize_start(child.signal_pin, time.monotonic() + 1)
                    self.assertEqual(os.read(gate_r, 2), b"1")
                    self.assertTrue(status.closed)
                    self.assertTrue(ready.closed)

        def check_pre_session_eof_cleanup():
            # Replace only the external C spawn boundary. The real supervisor,
            # pipes, birth-handle signal and consuming descriptor wait run here.
            self._outcome = None
            work = self.work / "pre-session-eof"
            work.mkdir()
            births, group_signals, direct_signals = [], [], []
            real_send, real_waitid = signal.pidfd_send_signal, os.waitid

            def early_death_spawn(cwd, argv, env, stdin_fd, out, err, status, keep, count, result):
                hold_r, hold_w = os.pipe()
                pid = os.fork()
                if pid == 0:
                    try:
                        os.close(hold_w)
                        os.read(hold_r, 1)
                    finally:
                        # No setsid, no status error byte and no bootstrap ACK.
                        os._exit(73)
                os.close(hold_r)
                try:
                    pin = os.pidfd_open(pid)
                    witness = os.dup(pin)
                    births.append((pid, pin, witness))
                    result[0], result[1] = pid, pin
                    self.assertEqual(os.getpgid(pid), os.getpgrp())
                finally:
                    os.close(hold_w)
                return 0

            def observe_signal(fd, sig, info=None, flags=0):
                if sig:
                    direct_signals.append((fd, sig, flags))
                return real_send(fd, sig, info, flags)

            try:
                with patch.object(self.api, "_load_native_spawn", return_value=early_death_spawn), \
                        patch.object(signal, "pidfd_send_signal", side_effect=observe_signal), \
                        patch.object(self.api, "_signal_group", side_effect=lambda *args: group_signals.append(args)):
                    self.failure("native_execution_failed", lambda: self.api._run_native(
                        [sys.executable, "-I", "-c", "pass"], cwd=work,
                        deadline=time.monotonic() + 3, limits=self.small_limits(),
                        stdout_path=work / "out", stderr_path=work / "err"))
                self.assertEqual(len(births), 1)
                pid, pin, witness = births[0]
                self.assertEqual(group_signals, [])
                self.assertEqual(direct_signals, [(pin, signal.SIGKILL, 0)])
                receipt = json.loads((work / "out.receipt.json").read_bytes())
                self.assertEqual((receipt["status"], receipt["diagnostic"], receipt["exit_code"]),
                                 ("FAIL", "native_execution_failed", 73))
                self.assertNotIn("cleanup_failure", receipt)
                with self.assertRaises(ChildProcessError):
                    real_waitid(os.P_PIDFD, witness, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            finally:
                for pid, _, witness in births:
                    try:
                        real_send(witness, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    try:
                        _fixture_wait(pid, time.monotonic() + 2)
                    except ChildProcessError:
                        pass
                    finally:
                        os.close(witness)

        with self.subTest(bootstrap_acknowledgement="pre-session-death"):
            self.assertEqual(_run_fixture_watchdog(check_pre_session_eof_cleanup, budget=10), ("pass", 0))

        # Each actual owned runtime-image descriptor gets one close attempt.
        trace_owner = object.__new__(self.api._RuntimeTrace)
        trace_fds = [os.open(os.devnull, os.O_RDONLY) for _ in range(2)]
        trace_owner.images = {str(index): (fd, None, None) for index, fd in enumerate(trace_fds)}
        trace_owned, trace_closes = set(trace_fds), []
        real_trace_close = os.close
        first_close_error = OSError(5, "Constructed first runtime-image close failure")

        def close_trace_image(fd):
            if fd not in trace_owned:
                return real_trace_close(fd)
            trace_closes.append(fd)
            real_trace_close(fd)
            trace_owned.remove(fd)
            if fd == trace_fds[0]:
                raise first_close_error

        try:
            with patch.object(self.api.os, "close", side_effect=close_trace_image):
                with self.assertRaises(OSError) as caught:
                    trace_owner.close()
            self.assertIs(caught.exception, first_close_error)
            self.assertEqual(trace_closes, trace_fds)
            self.assertEqual(trace_owner.images, {})
            self.assertEqual(trace_owned, set())
            for fd in trace_fds:
                with self.assertRaises(OSError):
                    os.fstat(fd)
        finally:
            for fd in tuple(trace_owned):
                real_trace_close(fd)
                trace_owned.remove(fd)


        # Output setup can consume either the shared or the command allowance.
        for deadline_kind in ("shared", "command"):
            with self.subTest(expired_native_admission=deadline_kind):
                admission_clock = [100.0]
                shared_cutoff = 101.0 if deadline_kind == "shared" else 110.0
                command_wall = 5 if deadline_kind == "shared" else 1
                self.counter += 1
                admission_work = self.work / ("expired-admission-" + str(self.counter))
                admission_work.mkdir()
                out_path, err_path = admission_work / "command.stdout", admission_work / "command.stderr"
                real_path_open = Path.open

                def expire_output_setup(path, *args, **kwargs):
                    stream = real_path_open(path, *args, **kwargs)
                    if path == err_path:
                        admission_clock[0] = 102.0
                    return stream

                with patch.object(self.api, "time", SimpleNamespace(
                        monotonic=lambda: admission_clock[0], sleep=time.sleep)), \
                        patch.object(Path, "open", new=expire_output_setup), \
                        patch.object(self.api, "_launch_native",
                                     side_effect=AssertionError("Expired admission must not launch")) as launch:
                    self.failure("deadline_exceeded", lambda: self.run_mocked_native(
                        [sys.executable, "-I", "-B", "-c", "pass"], cwd=admission_work,
                        deadline=shared_cutoff, limits=self.small_limits(wall=command_wall),
                        stdout_path=out_path, stderr_path=err_path))
                launch.assert_not_called()
                self.assertFalse((admission_work / "command.stdout.receipt.json").exists(),
                                 "Expired launch admission cannot start diagnostic persistence")

        # Exercise the actual bootstrap before exec and its environment boundary.
        # These bounded Python controls do not run a scientific executor.
        deadline_key = "OMNIGENIS_NATIVE_DEADLINE"
        gate_key = "OMNIGENIS_NATIVE_START_FD"
        ready_key = "OMNIGENIS_NATIVE_READY_FD"
        bootstrap_control = (
            "import json,os;print(json.dumps({'deadline_present':"
            + repr(deadline_key) + " in os.environ,'gate_present':" + repr(gate_key)
            + " in os.environ,'ready_present':" + repr(ready_key) + " in os.environ}))")
        for admission, expected_exit in (("granted", 0), ("expired", 124), ("held", 124), ("refused", 125),
                                         ("inherited-group", 125)):
            with self.subTest(bootstrap_admission=admission), ExitStack() as stack:
                start_r, start_w = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
                stack.callback(os.close, start_r)
                writer = stack.enter_context(os.fdopen(start_w, "wb", buffering=0))
                ready_r, ready_w = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
                stack.callback(os.close, ready_r)
                ready_writer = stack.enter_context(os.fdopen(ready_w, "wb", buffering=0))
                if admission in ("granted", "expired", "inherited-group"):
                    writer.write(b"1")
                if admission != "held":
                    writer.close()
                cutoff = time.monotonic() + (-1 if admission == "expired" else 10)
                bootstrap_environment = {
                    "PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C", "TZ": "UTC",
                    deadline_key: repr(cutoff), gate_key: str(start_r), ready_key: str(ready_w)}
                bootstrap_source = self.api._NATIVE_BOOTSTRAP
                inherited = (start_r, ready_w)
                if admission == "held":
                    # This fixture arms its short clock only after the parent
                    # observes the actual bootstrap ACK. Its extra clock pipe
                    # is outside the product grant/session/timeout logic.
                    arm_r, arm_w = os.pipe2(os.O_CLOEXEC)
                    stack.callback(os.close, arm_r)
                    arm_writer = stack.enter_context(os.fdopen(arm_w, "wb", buffering=0))
                    gate_boundary = "with os.fdopen(int(os.environ.pop('OMNIGENIS_NATIVE_START_FD'))"
                    self.assertEqual(bootstrap_source.count(gate_boundary), 1)
                    fixture_clock_arm = (
                        f"with os.fdopen({arm_r},'rb',buffering=0) as arm:\n"
                        " arm_poll=select.poll();arm_poll.register(arm,select.POLLIN)\n"
                        " if not arm_poll.poll(4000):raise SystemExit(125)\n"
                        " cutoff=float(arm.read(64))\n")
                    bootstrap_source = bootstrap_source.replace(
                        gate_boundary, fixture_clock_arm + gate_boundary, 1)
                    inherited += (arm_r,)
                argv = [sys.executable, "-I", "-S", "-B", "-c", bootstrap_source,
                        str(min(os.sched_getaffinity(0))), str(512 * 1024**2), "5", str(1024**2),
                        "plain", sys.executable, "-I", "-B", "-c", bootstrap_control]
                if admission == "held":
                    probe = self.api.subprocess.Popen(
                        argv, env=bootstrap_environment, pass_fds=inherited,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        start_new_session=True, text=True)
                    try:
                        ready_writer.close()
                        self.assertTrue(_fixture_poll([ready_r], 4), "Bootstrap ACK missed its startup window")
                        self.assertEqual(os.read(ready_r, 2), b"R")
                        armed_at = time.monotonic()
                        arm_writer.write(repr(armed_at + 0.2).encode("ascii"))
                        arm_writer.close()
                        stdout, stderr = probe.communicate(timeout=3)
                        self.assertGreaterEqual(time.monotonic() - armed_at, 0.2)
                        bootstrap_probe = subprocess.CompletedProcess(argv, probe.returncode, stdout, stderr)
                    finally:
                        if probe.poll() is None:
                            probe.kill()
                        probe.communicate(timeout=2)
                else:
                    bootstrap_probe = self.api.subprocess.run(
                        argv, env=bootstrap_environment, pass_fds=inherited, capture_output=True,
                        start_new_session=admission != "inherited-group", text=True, timeout=5, check=False)
                    ready_writer.close()
                    self.assertEqual(os.read(ready_r, 2),
                                     b"" if admission in ("expired", "inherited-group") else b"R")
                self.assertEqual(bootstrap_probe.stderr, "")
                self.assertEqual(bootstrap_probe.returncode, expected_exit)
                if expected_exit:
                    self.assertEqual(bootstrap_probe.stdout, "")
                else:
                    self.assertEqual(json.loads(bootstrap_probe.stdout),
                                     {"deadline_present": False, "gate_present": False, "ready_present": False})

        original_private_json = self.api._private_json
        receipt_fault = [OSError("Constructed command receipt failure")]

        def fail_receipt(path, value, **kwargs):
            if path.name.endswith(".receipt.json"):
                raise receipt_fault[0]
            return original_private_json(path, value, **kwargs)

        r1, r2 = fixture_pair()
        for receipt_error in (OSError("Constructed command receipt failure"),
                              self.api._Failure("resource_limit_exceeded")):
            receipt_fault[0] = receipt_error
            for error in (self.api._Failure("deadline_exceeded"), KeyboardInterrupt(), SystemExit(9)):
                with self.subTest(receipt_failure=type(receipt_error).__name__,
                                  command_failure=type(error).__name__):
                    self.counter += 1
                    work = self.work / ("failed-receipt-" + str(self.counter))
                    work.mkdir()
                    with patch.object(self.api, "_launch_native", side_effect=error), \
                            patch.object(self.api, "_private_json", side_effect=fail_receipt):
                        with self.assertRaises(type(error)) as caught:
                            self.run_mocked_native(
                                [sys.executable, "-I", "-B", "-c", "pass"], cwd=work,
                                deadline=time.monotonic() + 10, limits=self.small_limits(),
                                stdout_path=work / "command.stdout", stderr_path=work / "command.stderr")
                    self.assertIs(caught.exception, error)

            if qualify_pinned_runtime:
                # A successful command still requires its durable private receipt,
                # including when its caller is handling an unrelated exception.
                for caller_except in (False, True):
                    with self.subTest(successful_receipt_failure=type(receipt_error).__name__,
                                      caller_except=caller_except):
                        self.counter += 1
                        work = self.work / ("successful-receipt-refusal-" + str(self.counter))
                        work.mkdir()
                        caller_error = LookupError("Unrelated caller exception")

                        def successful_command():
                            return self.api._run_native(
                                [sys.executable, "-I", "-B", "-c", "pass"], cwd=work,
                                deadline=time.monotonic() + 10, limits=self.small_limits(),
                                stdout_path=work / "command.stdout", stderr_path=work / "command.stderr")

                        with patch.object(self.api, "_private_json", side_effect=fail_receipt):
                            with self.assertRaises(type(receipt_error)) as caught:
                                if caller_except:
                                    try:
                                        raise caller_error
                                    except LookupError:
                                        successful_command()
                                else:
                                    successful_command()
                        self.assertIs(caught.exception, receipt_error)
                        self.assertEqual(getattr(caller_error, "__notes__", []), [])

            workspaces = []

            def fail_observation(resources, workspace, deadline, profiles):
                workspaces.append(workspace)
                return self.run_mocked_native(
                    [sys.executable, "-I", "-B", "-c", "pass"], cwd=workspace,
                    deadline=deadline, limits=self.small_limits(),
                    stdout_path=workspace / "command.stdout", stderr_path=workspace / "command.stderr")

            with self.subTest(public_receipt_failure=type(receipt_error).__name__), \
                    patch.object(self.api, "_observe_resources", side_effect=fail_observation), \
                    patch.object(self.api, "_launch_native",
                                 side_effect=self.api._Failure("deadline_exceeded")), \
                    patch.object(self.api, "_private_json", side_effect=fail_receipt), \
                    patch.object(self.api, "_promote",
                                 side_effect=AssertionError("Failed command cannot promote")) as promotion:
                refused = self.api.align_paired_fastq(
                    r1, r2, bound_profile(r1, r2), execution_profile=execution_profile(),
                    resources=self.unused_resources())
                self.assertFalse(refused.is_valid)
                self.assertEqual(refused.artifacts, ())
                self.assertEqual(refused.to_dict()["canonical_payload"]["diagnostics"],
                                 [{"code": "deadline_exceeded"}])
                promotion.assert_not_called()
                self.assertEqual(len(workspaces), 1)
                stored = json.loads((workspaces[0] / "result.json").read_text())
                terminal = json.loads((workspaces[0] / "terminal.json").read_text())
                self.assertEqual(stored, refused.to_dict())
                self.assertEqual(terminal["status"], "INVALID")
                self.assertEqual(terminal["result_sha256"], digest(refused._canonical_json))
                self.assertEqual(terminal["artifact_ids"], [])

        # CONSTRUCTED_TEST_ONLY: drive supervisor failure/cleanup boundaries
        # with owned EOF pipes and no native child. Existing real-PID controls
        # below remain independent of these deliberately unreaped trace states.
        with patch.object(self.api, "_sealed_copy", side_effect=AssertionError("unexpected host runtime binding")):
            failure_guard = self.constructed_runtime_fixture()
        worker_status = self.api._RuntimeTrace._status

        def constructed_command(error=None, *, abort=None, worker_exit=False,
                                cleanup_error=None, signal_error=None, close_error=None,
                                empty_tracked=False, traced=True, wait_mode="timeout",
                                wait_error=None, group_mode="empty", initially_terminal=False,
                                shutdown_timeout=False, adopted_order=(), pipe_close_error=None,
                                fail_during_registration=False):
            self.counter += 1
            work = self.work / ("constructed-supervision-" + str(self.counter))
            work.mkdir()
            pid, worker, worker_two = 42001, 42002, 42003
            adopted_pids = {"worker": worker, "worker_two": worker_two}
            usage = SimpleNamespace(ru_maxrss=0, ru_utime=0.0, ru_stime=0.0)
            trace = SimpleNamespace(
                leader=None, leader_exit=None, leader_usage=None, complete=False,
                tids=set(), owned_tids=set(), pending={}, created_tracees=0)
            state = SimpleNamespace(trace=trace, stages=[], waits=[], wait_times=[],
                                    sleep_delays=[], launches=0, group_observations=[],
                                    wait_children=[], cleanup_deadlines=[], signal_observations=[],
                                    leader_returned=False, adopted_returns=[], consumed=[], child_peeks=[],
                                    receipt_observations=[])
            clock, drains = [100.0], [0]
            state.clock = clock
            pending_adopted = [role for role in adopted_order if role != "leader"]
            worker_usage = SimpleNamespace(ru_maxrss=999, ru_utime=9.0, ru_stime=4.0)

            def start(child):
                self.assertEqual(child, pid)
                trace.leader = child
                trace.tids.update((pid, worker))
                trace.owned_tids.update(trace.tids)
                if fail_during_registration:
                    raise error

            def drain():
                drains[0] += 1
                if shutdown_timeout:
                    self.assertLessEqual(drains[0], 7, "Shutdown exceeded its finite poll budget")
                    clock[0] += 2.0 if drains[0] == 1 else 1.0
                    return 0
                if abort is not None and drains[0] == 1:
                    if abort == "deadline_exceeded":
                        clock[0] += 2
                    return 0
                if worker_exit:
                    worker_status(trace, worker, self.api.signal.SIGTERM, None)
                if error is not None:
                    raise error
                trace.tids.clear()
                trace.leader_exit, trace.leader_usage = 0, usage
                return 0

            def kill_and_reap(cleanup_deadline=None):
                state.stages.append("kill_and_reap")
                state.cleanup_deadlines.append(cleanup_deadline)
                if shutdown_timeout:
                    clock[0] = max(clock[0], clock[0] + 5 if cleanup_deadline is None
                                   else cleanup_deadline)
                if empty_tracked:
                    trace.tids.clear()
                if cleanup_error is not None:
                    raise cleanup_error
                trace.tids.clear()
                trace.leader_exit, trace.leader_usage = -self.api.signal.SIGKILL, usage

            def close():
                state.stages.append("trace_close")
                if close_error is not None:
                    raise close_error

            def signal_group(child, sig):
                self.assertEqual(child, pid)
                state.signal_observations.append((sig, clock[0]))
                state.stages.append("signal_group")
                if sig == self.api.signal.SIGKILL and signal_error is not None:
                    raise signal_error

            def peek(kind, child, options):
                self.assertEqual((kind, options), (os.P_PID, os.WEXITED | os.WNOHANG | os.WNOWAIT))
                self.assertFalse(state.leader_returned)
                if child == pid:
                    state.waits.append(options)
                    state.wait_children.append(child)
                    state.wait_times.append(clock[0])
                    self.assertLessEqual(len(state.waits), 7, "Cleanup exceeded the finite wait budget")
                    if shutdown_timeout and not initially_terminal:
                        clock[0] = min(107.0, clock[0] + (2.0 if len(state.waits) == 1 else 1.0))
                        return None
                    if not initially_terminal:
                        if len(state.waits) == 1:
                            raise error
                        if wait_error is not None:
                            raise wait_error
                        if not adopted_order and (wait_mode != "reaped" or len(state.waits) < 3):
                            return None
                    return SimpleNamespace(si_pid=pid, si_code=os.CLD_EXITED if initially_terminal else os.CLD_KILLED,
                                           si_status=0 if initially_terminal else signal.SIGKILL)
                self.assertIn(child, adopted_pids.values())
                state.child_peeks.append((child, clock[0]))
                if not any(adopted_pids[role] == child for role in pending_adopted):
                    return None
                if adopted_order[0] == "leader" and len(state.child_peeks) == 1:
                    return None  # The leader became terminal before this adoptee.
                if shutdown_timeout and not any(sig == signal.SIGKILL and stamp == 107
                                                for sig, stamp in state.signal_observations):
                    return None
                return SimpleNamespace(si_pid=child, si_code=os.CLD_KILLED, si_status=signal.SIGTERM)

            def wait(child, options):
                self.assertEqual(options, os.WNOHANG)
                self.assertFalse(state.leader_returned)
                state.consumed.append((child, clock[0]))
                if child == pid:
                    self.assertEqual(pending_adopted, [], "Adoptees must be collected before the leader")
                    state.leader_returned = True
                    return pid, 0 if initially_terminal else signal.SIGKILL, usage
                role = pending_adopted.pop(0)
                self.assertEqual(child, adopted_pids[role])
                self.assertEqual(state.child_peeks[-1], (child, clock[0]))
                state.adopted_returns.append(role)
                return child, signal.SIGTERM, worker_usage

            def cleanup_sleep(delay):
                self.assertGreater(delay, 0)
                self.assertLessEqual(delay, 0.01)
                state.sleep_delays.append(delay)
                # Constructed scheduling delay; no child or real sleep is created.
                clock[0] += 1.0

            def group_usage(child):
                self.assertEqual(child, pid)
                state.group_observations.append(clock[0])
                self.assertLessEqual(len(state.group_observations), 8,
                                     "Cleanup exceeded the finite membership budget")
                if (initially_terminal and len(state.group_observations) == 1
                        and not shutdown_timeout):
                    raise error
                if shutdown_timeout and initially_terminal:
                    clock[0] = min(107.0, clock[0] + (2.0 if len(state.group_observations) == 1 else 1.0))
                if group_mode == "unreadable":
                    raise PermissionError(13, "Constructed group observation failure")
                members = ([worker] if group_mode == "persistent"
                           or (group_mode == "clears" and len(state.group_observations) < 3) else [])
                if not traced and (initially_terminal or (wait_mode == "reaped" and len(state.waits) >= 3)):
                    members.insert(0, pid)
                if adopted_order:
                    members = [pid] + [adopted_pids[role] for role in pending_adopted]
                if not traced:
                    self.assertFalse(state.leader_returned, "Released group identity must not be sampled")
                return (512 * 1024**2 if abort == "resource_limit_exceeded" else 0, 0.0, members)

            trace.start, trace.drain, trace.kill_and_reap, trace.close = start, drain, kill_and_reap, close
            trace.finish = lambda: setattr(trace, "complete", True)
            trace.receipt = lambda: {
                "method": "constructed-supervisor-boundary",
                "status": "PASS" if trace.complete else "FAIL",
                "complete": trace.complete, "tracee_ids": sorted(trace.owned_tids),
                "remaining_tracees": len(trace.tids),
            }

            def invoke():
                streams = []
                try:
                    for _ in range(2):
                        read_fd, write_fd = os.pipe()
                        os.close(write_fd)
                        streams.append(os.fdopen(read_fd, "rb", buffering=0))
                    state.reader_close_attempts = []

                    class CheckedReader:
                        def __init__(reader, stream, label):
                            reader.stream, reader.label = stream, label

                        def fileno(reader):
                            return reader.stream.fileno()

                        @property
                        def closed(reader):
                            return reader.stream.closed

                        def close(reader):
                            state.reader_close_attempts.append(reader.label)
                            reader.stream.close()
                            if reader.label == "stdout":
                                raise pipe_close_error

                    readers = streams if pipe_close_error is None else [
                        CheckedReader(stream, label) for stream, label in zip(streams, ("stdout", "stderr"))]
                    proc = SimpleNamespace(pid=pid, stdout=readers[0], stderr=readers[1], returncode=None)
                    store_receipt = self.api._store_command_receipt

                    def observe_receipt(path, receipt, deadline):
                        observation = [path, None, clock[0], deadline]
                        state.receipt_observations.append(observation)
                        try:
                            return store_receipt(path, receipt, deadline)
                        finally:
                            observation[1] = copy.deepcopy(receipt)

                    with ExitStack() as stack:
                        launch = stack.enter_context(patch.object(self.api, "_launch_native", return_value=proc))
                        stack.enter_context(patch.object(self.api, "_store_command_receipt", side_effect=observe_receipt))
                        stack.enter_context(patch.object(self.api, "_RuntimeTrace", return_value=trace))
                        if traced:
                            stack.enter_context(patch.object(os, "pidfd_open", side_effect=ProcessLookupError))
                        stack.enter_context(patch.object(self.api, "_signal_group", side_effect=signal_group))
                        stack.enter_context(patch.object(self.api.os, "wait4", side_effect=wait))
                        stack.enter_context(patch.object(self.api.time, "monotonic", side_effect=lambda: clock[0]))
                        if not traced:
                            # This synthetic child has the session and pin a real
                            # Popen group leader would own through its first wait.
                            stack.enter_context(patch.object(os, "pidfd_open", side_effect=lambda _: os.dup(streams[0].fileno())))
                            stack.enter_context(patch.object(os, "waitid", side_effect=peek))
                            stack.enter_context(patch.object(os, "getpgid", side_effect=lambda child:
                                pid if child in adopted_pids.values() else self.fail("Unowned child")))
                            stack.enter_context(patch.object(signal, "pidfd_send_signal",
                                side_effect=lambda fd, sig, info=None, flags=0: signal_group(pid, sig) if sig else None))
                            stack.enter_context(patch.object(self.api.time, "sleep", side_effect=cleanup_sleep))
                        stack.enter_context(patch.object(
                            self.api, "_group_usage", side_effect=group_usage))
                        try:
                            return self.run_mocked_native(
                                [f"/proc/self/fd/{failure_guard.executable_fd}"], cwd=work,
                                deadline=130.0, limits=self.small_limits(wall=1),
                                stdout_path=work / "command.stdout", stderr_path=work / "command.stderr",
                                runtime_guard=failure_guard if traced else None,
                                execution_role="SCIENTIFIC_EXECUTOR" if traced else "LOCAL_CONTROL",
                                cpu=min(os.sched_getaffinity(0)))
                        finally:
                            state.launches = launch.call_count
                            state.readers_closed_at_return = tuple(stream.closed for stream in streams)
                finally:
                    for stream in streams:
                        stream.close()

            return invoke, work, state

        def command_receipt_evidence(work, state):
            # Cleanup details remain observable in memory after a cutoff, but
            # exhausted diagnostic storage cannot become a test requirement.
            # Calls with remaining budget still require the real saved bytes.
            self.assertEqual(len(state.receipt_observations), 1)
            path, receipt, observed_at, deadline = state.receipt_observations[0]
            self.assertEqual(path, work / "command.stdout.receipt.json")
            if observed_at >= deadline:
                self.assertEqual(receipt["status"], "FAIL")
                self.assertFalse(path.exists(), "Expired refusal attempted canonical receipt persistence")
                return receipt
            saved = json.loads(path.read_bytes())
            self.assertEqual(saved, receipt)
            return saved

        # The ordinary EOF path must close both actual readers before any fixture fallback.
        eof_command, _, eof_state = constructed_command()
        self.assertEqual(eof_command()["status"], "PASS")
        self.assertEqual(eof_state.readers_closed_at_return, (True, True))

        # Known refusal must not enter explicit output durability operations
        # after terminal observation. Successful output still requires both syncs.
        for diagnostic in (None, "resource_limit_exceeded", "deadline_exceeded"):
            with self.subTest(output_durability_after_monitor=diagnostic):
                invoke, work, state = constructed_command(
                    abort=diagnostic if diagnostic == "resource_limit_exceeded" else None)
                if diagnostic == "deadline_exceeded":
                    real_drain = state.trace.drain

                    def terminal_at_cutoff():
                        events = real_drain()
                        state.clock[0] = 101.0
                        return events

                    state.trace.drain = terminal_at_cutoff
                output_paths = (work / "command.stdout", work / "command.stderr")
                actions = []
                real_open, real_fsync = Path.open, os.fsync

                class ObservedOutput:
                    def __init__(stream, underlying, path):
                        stream.underlying, stream.path = underlying, path

                    def __enter__(stream):
                        stream.underlying.__enter__()
                        return stream

                    def __exit__(stream, *args):
                        return stream.underlying.__exit__(*args)

                    def __getattr__(stream, name):
                        return getattr(stream.underlying, name)

                    def flush(stream):
                        actions.append(("flush", stream.path.name))
                        return stream.underlying.flush()

                def observe_open(path, *args, **kwargs):
                    stream = real_open(path, *args, **kwargs)
                    return ObservedOutput(stream, path) if path in output_paths else stream

                def observe_fsync(fd):
                    path = Path(os.readlink(f"/proc/self/fd/{fd}"))
                    if path in output_paths:
                        actions.append(("fsync", path.name))
                    return real_fsync(fd)

                with patch.object(Path, "open", new=observe_open), \
                        patch.object(self.api.os, "fsync", side_effect=observe_fsync):
                    if diagnostic is None:
                        self.assertEqual(invoke()["status"], "PASS")
                    else:
                        self.failure(diagnostic, invoke)
                self.assertEqual(actions, [] if diagnostic is not None else [
                    ("flush", "command.stdout"), ("flush", "command.stderr"),
                    ("fsync", "command.stdout"), ("fsync", "command.stderr")])
                self.assertEqual(state.readers_closed_at_return, (True, True))
                saved = command_receipt_evidence(work, state)
                self.assertEqual(saved["status"], "PASS" if diagnostic is None else "FAIL")
                if diagnostic is not None:
                    self.assertEqual(saved["diagnostic"], diagnostic)

        # The constructed command has one second, while the shared deadline is 130.
        for boundary in ("on time", "trace close", "durable write", "publication", "late final close",
                         "failed final close", "interrupted final close", "late publication with truncate denied",
                         "late publication with refusal write denied", "write interrupt",
                         "write interrupt with cleanup failure"):
            with self.subTest(command_receipt_boundary=boundary):
                invoke, work, state = constructed_command()
                path = work / "command.stdout.receipt.json"
                interrupt = KeyboardInterrupt("Constructed receipt interruption after fsync")
                close_error = OSError("Constructed close failure after release")
                write_statuses, held_closes, truncations = [], [], []
                real_close, real_link = state.trace.close, os.link
                real_cleanup, real_open = tempfile.TemporaryDirectory.cleanup, Path.open
                real_fsync = os.fsync

                def close_trace():
                    real_close()
                    if boundary == "trace close":
                        state.clock[0] = 101.0

                def write_receipt(target, value, **kwargs):
                    self.assertLess(state.clock[0], 101., "Receipt storage began after its effective cutoff")
                    if value["status"] == "FAIL" and boundary == "late publication with refusal write denied":
                        raise PermissionError("Constructed refusal storage failure")
                    original_private_json(target, value, **kwargs)
                    write_statuses.append(value["status"])
                    if value["status"] == "PASS":
                        if boundary == "durable write":
                            state.clock[0] = 101.0
                        elif boundary.startswith("write interrupt"):
                            raise interrupt

                def publish_receipt(source, target, **kwargs):
                    real_link(source, target, **kwargs)
                    if target == path and (boundary == "publication" or boundary.startswith("late publication")):
                        state.clock[0] = 101.0

                def clean_directory(directory):
                    real_cleanup(directory)
                    if boundary == "write interrupt with cleanup failure":
                        raise OSError("Constructed directory cleanup failure")

                def open_receipt(target, mode="r", *args, **kwargs):
                    if target == path and "+" in mode and boundary == "late publication with refusal write denied":
                        raise PermissionError("Constructed canonical reopen denial")
                    stream = real_open(target, mode, *args, **kwargs)
                    if target == path or target.name != path.name or mode != "r+b":
                        return stream

                    class HeldReceipt:
                        def fileno(self):
                            return stream.fileno()

                        @property
                        def closed(self):
                            return stream.closed

                        def truncate(self, length):
                            self.assertLess(state.clock[0], 101., "Receipt truncation began after its cutoff")
                            truncations.append(length)
                            if boundary == "late publication with truncate denied":
                                raise PermissionError("Constructed held-descriptor truncation failure")
                            return stream.truncate(length)

                        def close(self):
                            held_closes.append(True)
                            if boundary == "interrupted final close" and len(held_closes) == 1:
                                raise interrupt
                            stream.close()
                            if boundary == "late final close":
                                state.clock[0] = 101.0
                            elif boundary == "failed final close":
                                raise close_error

                    return HeldReceipt()

                def receipt_fsync(fd):
                    self.assertLess(state.clock[0], 101., "Receipt fsync began after its effective cutoff")
                    return real_fsync(fd)

                with patch.object(state.trace, "close", side_effect=close_trace), \
                        patch.object(self.api, "_private_json", side_effect=write_receipt), \
                        patch.object(os, "link", side_effect=publish_receipt), \
                        patch.object(os, "fsync", side_effect=receipt_fsync), \
                        patch.object(tempfile.TemporaryDirectory, "cleanup", new=clean_directory), \
                        patch.object(Path, "open", new=open_receipt):
                    if boundary == "on time":
                        received = invoke()
                        self.assertEqual(json.loads(path.read_bytes()), received)
                        self.assertEqual(received["status"], "PASS")
                        self.assertEqual(write_statuses, ["PASS"])
                    elif boundary.startswith("write interrupt"):
                        with self.assertRaises(KeyboardInterrupt) as caught:
                            invoke()
                        self.assertIs(caught.exception, interrupt)
                        self.assertFalse(path.exists())
                        if boundary == "write interrupt with cleanup failure":
                            self.assertIn("_run_native.receipt: OSError", interrupt.__notes__)
                    elif boundary in ("failed final close", "interrupted final close"):
                        expected = close_error if boundary == "failed final close" else interrupt
                        with self.assertRaises(type(expected)) as caught:
                            invoke()
                        self.assertIs(caught.exception, expected)
                        self.assertEqual(len(held_closes), 1 if boundary == "failed final close" else 2)
                        failure = json.loads(path.read_bytes())
                        self.assertEqual((failure["status"], failure["diagnostic"]), ("FAIL", "native_execution_failed"))
                    else:
                        with self.assertRaises(self.api._Failure) as refused:
                            invoke()
                        self.assertEqual(refused.exception.code, "deadline_exceeded")
                        self.assertEqual(truncations, [])
                        self.assertNotIn("_run_native.receipt: PermissionError",
                                         getattr(refused.exception, "__notes__", []))
                        if boundary in ("trace close", "durable write"):
                            self.assertFalse(path.exists())
                        else:
                            # The admitted publication finished too late. Its
                            # bytes remain a stale diagnostic; the raised error,
                            # failed in-memory receipt and absent result/seal
                            # prohibit qualification or scientific promotion.
                            self.assertEqual(json.loads(path.read_bytes())["status"], "PASS")
                        failed = state.receipt_observations[0][1]
                        self.assertEqual((failed["status"], failed["diagnostic"]),
                                         ("FAIL", "deadline_exceeded"))
                        self.assertEqual(write_statuses, [] if boundary == "trace close" else ["PASS"])
                        self.assertFalse((work / "result.json").exists())
                        self.assertFalse((work / "terminal.json").exists())
                self.assertEqual(state.launches, 1)
                self.assertEqual(state.readers_closed_at_return, (True, True))
                self.assertEqual(list(work.glob(".command-receipt-*")), [])

        # Inspect the real pipe readers before the fixture can close them itself.
        for stop in ("second_registration", "before_first_drain"):
            with self.subTest(interrupted_pipe_readers=stop):
                primary = KeyboardInterrupt("Constructed supervisor interruption")
                secondary = OSError(5, "Constructed pipe cleanup failure")
                invoke, _, state = constructed_command(primary, pipe_close_error=secondary)
                registrations = []
                real_register = self.api.selectors.DefaultSelector.register

                def register_or_interrupt(selector, fileobj, events, data=None):
                    registrations.append(fileobj)
                    if stop == "second_registration" and len(registrations) == 2:
                        raise primary
                    return real_register(selector, fileobj, events, data)

                with patch.object(self.api.selectors.DefaultSelector, "register", new=register_or_interrupt):
                    with self.assertRaises(KeyboardInterrupt) as caught:
                        invoke()
                self.assertIs(caught.exception, primary)
                self.assertEqual(len(registrations), 2)
                self.assertEqual(state.readers_closed_at_return, (True, True))
                self.assertCountEqual(state.reader_close_attempts, ["stdout", "stderr"])
                self.assertEqual(state.stages.count("kill_and_reap"), 1)

        for new_cancellation in (KeyboardInterrupt("Constructed receipt cancellation"), SystemExit(19)):
            for prior_failure in (self.api._Failure("deadline_exceeded"),
                                  KeyboardInterrupt("Original interruption"), SystemExit(23)):
                with self.subTest(command_error=type(prior_failure).__name__,
                                  receipt_cancellation=type(new_cancellation).__name__):
                    self.counter += 1
                    work = self.work / ("receipt-cancellation-" + str(self.counter))
                    work.mkdir()
                    expected = (prior_failure if isinstance(prior_failure, (KeyboardInterrupt, SystemExit))
                                else new_cancellation)
                    receipt_fault[0] = new_cancellation
                    with patch.object(self.api, "_launch_native", side_effect=prior_failure), \
                            patch.object(self.api, "_private_json", side_effect=fail_receipt) as store:
                        with self.assertRaises(type(expected)) as caught:
                            self.run_mocked_native(
                                [sys.executable, "-I", "-B", "-c", "pass"], cwd=work,
                                deadline=time.monotonic() + 10, limits=self.small_limits(),
                                stdout_path=work / "command.stdout", stderr_path=work / "command.stderr")
                    self.assertIs(caught.exception, expected)
                    store.assert_called_once()

        # Normal shutdown and exception cleanup consume one absolute allowance.
        # These bounded clock steps exercise both traced and untraced entry paths.
        for traced_cleanup in (True, False):
            with self.subTest(shared_shutdown_cutoff=traced_cleanup):
                invoke, work, state = constructed_command(
                    abort="deadline_exceeded", traced=traced_cleanup,
                    shutdown_timeout=True, group_mode="persistent")
                with self.assertRaises(self.api._Failure) as caught:
                    invoke()
                self.assertEqual(caught.exception.code, "deadline_exceeded")
                terminated = [stamp for sig, stamp in state.signal_observations
                              if sig == self.api.signal.SIGTERM]
                self.assertEqual(len(terminated), 1)
                cutoff = terminated[0] + 5
                self.assertEqual(state.clock[0], cutoff)
                if traced_cleanup:
                    self.assertEqual(state.cleanup_deadlines, [cutoff])
                else:
                    self.assertEqual(state.wait_children, [42001] * len(state.waits))
                    self.assertEqual(state.consumed, [])
                    self.assertEqual(state.wait_times[-1], cutoff)
                    self.assertEqual(state.sleep_delays, [])
                saved = command_receipt_evidence(work, state)
                self.assertEqual(saved["status"], "FAIL")
                self.assertEqual(saved["diagnostic"], "deadline_exceeded")


        # At an already-expired shared cutoff only one final nonblocking wait
        # remains. A second ready adoptee must remain explicit failure evidence.
        invoke, work, state = constructed_command(
            traced=False, shutdown_timeout=True, initially_terminal=True,
            adopted_order=("worker", "worker_two"))
        with self.assertRaises(self.api._Failure) as caught:
            invoke()
        self.assertEqual(caught.exception.code, "deadline_exceeded")
        terminated = [stamp for sig, stamp in state.signal_observations
                      if sig == self.api.signal.SIGTERM]
        self.assertEqual(len(terminated), 1)
        cutoff = terminated[0] + 5
        self.assertEqual(state.clock[0], cutoff)
        self.assertEqual(state.wait_children, [42001])
        self.assertEqual(state.consumed, [(42002, cutoff)])
        self.assertEqual(state.adopted_returns, ["worker"])
        self.assertEqual(state.sleep_delays, [])
        saved = command_receipt_evidence(work, state)
        self.assertEqual(saved["status"], "FAIL")
        self.assertEqual(saved["diagnostic"], "deadline_exceeded")
        self.assertIsNone(saved["exit_code"])
        self.assertIsNone(saved["final_maxrss_bytes"])
        self.assertNotIn("user_seconds", saved)
        self.assertNotIn("system_seconds", saved)
        cleanup = saved["cleanup_failure"]
        self.assertEqual([item["stage"] for item in cleanup["errors"]], ["leader_wait", "group_wait"])
        self.assertEqual(cleanup["remaining_group_member_ids"], [42001, 42003])
        self.assertEqual(cleanup["remaining_group_members"], 2)
        self.assertIs(cleanup["group_exit_verified"], False)
        self.assertEqual(cleanup["unreaped_leader_pid"], 42001)

        # Group-scoped waits consume adopted children without substituting their
        # terminal status or usage for the leader's independently observed exit.
        for initially_terminal, order in (
                (False, ("worker", "leader")),
                (False, ("leader", "worker")),
                (True, ("worker",))):
            with self.subTest(adopted_child_order=order, initially_terminal=initially_terminal):
                error = self.api._Failure("deadline_exceeded")
                invoke, work, state = constructed_command(
                    error, traced=False, initially_terminal=initially_terminal, adopted_order=order)
                with self.assertRaises(self.api._Failure) as caught:
                    invoke()
                self.assertIs(caught.exception, error)
                self.assertEqual(state.adopted_returns, ["worker"])
                self.assertEqual([child for child, _ in state.consumed], [42002, 42001])
                self.assertEqual(len(state.child_peeks), 2 if order[0] == "leader" else 1)
                self.assertEqual(state.wait_children, [42001] * (1 if initially_terminal else 2))
                saved = command_receipt_evidence(work, state)
                self.assertEqual(saved["diagnostic"], "deadline_exceeded")
                self.assertEqual(saved["exit_code"], 0 if initially_terminal else -self.api.signal.SIGKILL)
                self.assertEqual(saved["final_maxrss_bytes"], 0)
                self.assertEqual((saved["user_seconds"], saved["system_seconds"]), (0.0, 0.0))
                self.assertNotIn("cleanup_failure", saved)

        for abort, diagnostic in ((None, "native_execution_failed"),
                                  ("deadline_exceeded", "deadline_exceeded"),
                                  ("resource_limit_exceeded", "resource_limit_exceeded")):
            with self.subTest(worker_exit_after_abort=abort):
                invoke, work, state = constructed_command(abort=abort, worker_exit=True)
                with self.assertRaises(self.api._Failure) as caught:
                    invoke()
                self.assertEqual(caught.exception.code, diagnostic)
                self.assertEqual(str(caught.exception), diagnostic)
                saved = command_receipt_evidence(work, state)
                self.assertEqual(saved["status"], "FAIL")
                self.assertEqual(saved["diagnostic"], diagnostic)
                self.assertEqual(saved["runtime_binding"]["remaining_tracees"], 0)
                self.assertNotIn("cleanup_failure", saved)
                self.assertEqual(state.launches, 1)

        for cleanup_error in (self.api._Failure("native_execution_failed"), OSError(5, "Constructed reap failure")):
            for error in (self.api._Failure("deadline_exceeded"), KeyboardInterrupt(), SystemExit(9)):
                with self.subTest(cleanup_failure=type(cleanup_error).__name__,
                                  original_failure=type(error).__name__):
                    invoke, work, state = constructed_command(error, cleanup_error=cleanup_error)
                    with self.assertRaises(type(error)) as caught:
                        invoke()
                    self.assertIs(caught.exception, error)
                    saved = command_receipt_evidence(work, state)
                    self.assertEqual(saved["status"], "FAIL")
                    self.assertEqual(saved["diagnostic"],
                                     error.code if isinstance(error, self.api._Failure) else "native_execution_failed")
                    cleanup = saved["cleanup_failure"]
                    self.assertEqual(cleanup["status"], "FAIL")
                    self.assertFalse(cleanup["reaping_verified"])
                    self.assertEqual(cleanup["remaining_tracee_ids"], sorted(state.trace.tids))
                    self.assertEqual(cleanup["remaining_tracees"], len(state.trace.tids))
                    self.assertGreater(cleanup["remaining_tracees"], 0)
                    self.assertEqual(cleanup["unreaped_leader_pid"], state.trace.leader)
                    self.assertEqual(cleanup["errors"], [{
                        "stage": "kill_and_reap", "exception_type": type(cleanup_error).__name__,
                        "diagnostic": "native_execution_failed",
                        "errno": cleanup_error.errno if isinstance(cleanup_error, OSError) else None,
                    }])
                    self.assertEqual(state.stages, ["kill_and_reap", "trace_close"])
                    self.assertEqual(state.launches, 1)

        with self.subTest(cleanup_failure="empty_known_tracees_does_not_prove_group_empty"):
            error = self.api._Failure("deadline_exceeded")
            invoke, work, state = constructed_command(
                error, cleanup_error=self.api._Failure("native_execution_failed"), empty_tracked=True)
            with self.assertRaises(self.api._Failure) as caught:
                invoke()
            self.assertIs(caught.exception, error)
            saved = command_receipt_evidence(work, state)
            self.assertEqual(saved["status"], "FAIL")
            self.assertEqual(saved["cleanup_failure"]["remaining_tracee_ids"], [])
            self.assertEqual(saved["cleanup_failure"]["remaining_tracees"], 0)
            self.assertFalse(saved["cleanup_failure"]["reaping_verified"])

        for stages in (("signal_group",), ("trace_close",),
                       ("signal_group", "kill_and_reap", "trace_close")):
            with self.subTest(cleanup_stages=stages):
                error = self.api._Failure("deadline_exceeded")
                invoke, work, state = constructed_command(
                    error, fail_during_registration=True,
                    signal_error=OSError(5, "Constructed signal failure") if "signal_group" in stages else None,
                    cleanup_error=self.api._Failure("native_execution_failed") if "kill_and_reap" in stages else None,
                    close_error=OSError(5, "Constructed close failure") if "trace_close" in stages else None)
                with self.assertRaises(self.api._Failure) as caught:
                    invoke()
                self.assertIs(caught.exception, error)
                saved = command_receipt_evidence(work, state)
                self.assertEqual(saved["status"], "FAIL")
                self.assertEqual(saved["diagnostic"], "deadline_exceeded")
                self.assertEqual(tuple(row["stage"] for row in saved["cleanup_failure"]["errors"]), stages)
                self.assertEqual(state.stages, ["signal_group", "kill_and_reap", "trace_close"])
                self.assertEqual(saved["cleanup_failure"]["reaping_verified"], "kill_and_reap" not in stages)
                self.assertEqual(saved["cleanup_failure"]["remaining_tracee_ids"], sorted(state.trace.tids))

        # The untraced branch is shared by discovery and local controls.
        # No signal outcome permits a blocking or unbounded leader wait.
        for signal_error in (None, OSError(5, "Constructed signal failure"),
                             self.api._Failure("native_execution_failed")):
            for error in (self.api._Failure("deadline_exceeded"),
                          self.api._Failure("resource_limit_exceeded"),
                          KeyboardInterrupt(), SystemExit(9)):
                for wait_mode in ("timeout", "reaped"):
                    with self.subTest(untraced_signal=type(signal_error).__name__,
                                      original_failure=type(error).__name__,
                                      original_diagnostic=getattr(error, "code", None),
                                      leader_wait=wait_mode):
                        invoke, work, state = constructed_command(
                            error, traced=False, signal_error=signal_error, wait_mode=wait_mode)
                        with self.assertRaises(type(error)) as caught:
                            invoke()
                        self.assertIs(caught.exception, error)
                        self.assertEqual(state.launches, 1)
                        self.assertGreaterEqual(len(state.waits), 3)
                        self.assertTrue(all(options == os.WEXITED | os.WNOHANG | os.WNOWAIT for options in state.waits))
                        saved = command_receipt_evidence(work, state)
                        self.assertEqual(saved["status"], "FAIL")
                        self.assertEqual(saved["diagnostic"],
                                         error.code if isinstance(error, self.api._Failure)
                                         else "native_execution_failed")
                        self.assertEqual(saved["runtime_binding"]["status"], "NOT_APPLICABLE")
                        expected_stages = ["signal_group"] if signal_error is not None else []
                        if wait_mode == "timeout":
                            self.assertEqual(state.wait_times[-1] - state.wait_times[1], 5.0)
                            self.assertEqual(len(state.waits), 7)
                            self.assertEqual(len(state.sleep_delays), 5)
                            expected_stages.append("leader_wait")
                            self.assertIsNone(saved["exit_code"])
                        else:
                            self.assertEqual(len(state.waits), 3)
                            self.assertEqual(state.wait_times[-1] - state.wait_times[1], 1.0)
                            self.assertEqual(state.sleep_delays, [0.01])
                            if signal_error is None:
                                self.assertEqual(saved["exit_code"], -self.api.signal.SIGKILL)
                                self.assertEqual([child for child, _ in state.consumed], [42001])
                            else:
                                expected_stages.append("group_child_wait")
                                self.assertIsNone(saved["exit_code"])
                                self.assertEqual(state.consumed, [])
                        if expected_stages:
                            cleanup = saved["cleanup_failure"]
                            self.assertEqual(cleanup["status"], "FAIL")
                            self.assertEqual([row["stage"] for row in cleanup["errors"]], expected_stages)
                            self.assertEqual(cleanup["unreaped_leader_pid"],
                                             42001 if wait_mode == "timeout" or signal_error is not None else None)
                            self.assertFalse(cleanup["reaping_verified"])
                            self.assertIsNone(cleanup["remaining_tracee_ids"])
                            self.assertIsNone(cleanup["remaining_tracees"])
                            if wait_mode == "timeout":
                                self.assertEqual(cleanup["errors"][-1], {
                                    "stage": "leader_wait", "exception_type": "_Failure",
                                    "diagnostic": "native_execution_failed", "errno": None,
                                })
                        else:
                            self.assertNotIn("cleanup_failure", saved)


        # Exception cleanup may observe a terminal leader. It must retain that
        # leader's identity until the group has been observed to clear.
        group_cases = [(mode, already, "deadline_exceeded")
                       for mode in ("persistent", "clears", "unreadable")
                       for already in (False, True)]
        group_cases += [("persistent", False, "KeyboardInterrupt"),
                        ("persistent", True, "SystemExit")]
        for group_mode, initially_terminal, failure_kind in group_cases:
            with self.subTest(untraced_group=group_mode, initially_terminal=initially_terminal,
                              initiating_failure=failure_kind):
                error = (KeyboardInterrupt() if failure_kind == "KeyboardInterrupt"
                         else SystemExit(9) if failure_kind == "SystemExit"
                         else self.api._Failure(failure_kind))
                invoke, work, state = constructed_command(
                    error, traced=False, wait_mode="reaped", group_mode=group_mode,
                    initially_terminal=initially_terminal)
                with self.assertRaises(type(error)) as caught:
                    invoke()
                self.assertIs(caught.exception, error)
                self.assertEqual(state.launches, 1)
                self.assertTrue(state.group_observations)
                self.assertEqual(state.wait_children, [42001] * (1 if initially_terminal else 3))
                saved = command_receipt_evidence(work, state)
                self.assertEqual(saved["status"], "FAIL")
                self.assertEqual(saved["diagnostic"],
                                 error.code if isinstance(error, self.api._Failure)
                                 else "native_execution_failed")
                if group_mode == "clears":
                    self.assertEqual(saved["exit_code"], 0 if initially_terminal else -signal.SIGKILL)
                    self.assertEqual([child for child, _ in state.consumed], [42001])
                    self.assertGreaterEqual(len(state.group_observations), 3)
                    self.assertNotIn("cleanup_failure", saved)
                else:
                    cleanup = saved["cleanup_failure"]
                    self.assertEqual(cleanup["status"], "FAIL")
                    self.assertIsNone(saved["exit_code"])
                    self.assertEqual(state.consumed, [])
                    self.assertEqual(cleanup["unreaped_leader_pid"], 42001)
                    self.assertFalse(cleanup["group_exit_verified"])
                    self.assertIsNone(cleanup["remaining_tracee_ids"])
                    self.assertIsNone(cleanup["remaining_tracees"])
                    if group_mode == "persistent":
                        self.assertEqual(cleanup["remaining_group_member_ids"], [42001, 42002])
                        self.assertEqual(cleanup["remaining_group_members"], 2)
                        self.assertEqual([row["stage"] for row in cleanup["errors"]], ["leader_wait", "group_wait"])
                        self.assertEqual(len(state.sleep_delays), 5)
                        self.assertEqual(state.group_observations[-1] - state.group_observations[0], 5.0)
                    else:
                        self.assertIsNone(cleanup["remaining_group_member_ids"])
                        self.assertIsNone(cleanup["remaining_group_members"])
                        self.assertEqual({row["stage"] for row in cleanup["errors"]},
                                         {"group_observation", "group_child_wait"})
                        for row in cleanup["errors"]:
                            self.assertEqual((row["exception_type"], row["diagnostic"], row["errno"]),
                                             ("PermissionError", "native_execution_failed", 13))

        # Both unresolved obligations consume one shared five-second budget.
        error = self.api._Failure("resource_limit_exceeded")
        invoke, work, state = constructed_command(
            error, traced=False, group_mode="persistent", wait_mode="timeout")
        with self.assertRaises(self.api._Failure) as caught:
            invoke()
        self.assertIs(caught.exception, error)
        self.assertEqual(len(state.waits), 7)
        self.assertEqual(state.wait_times[-1] - state.wait_times[1], 5.0)
        self.assertEqual(len(state.sleep_delays), 5)
        saved = command_receipt_evidence(work, state)
        self.assertEqual(saved["diagnostic"], "resource_limit_exceeded")
        cleanup = saved["cleanup_failure"]
        self.assertEqual([row["stage"] for row in cleanup["errors"]], ["leader_wait", "group_wait"])
        self.assertEqual(cleanup["unreaped_leader_pid"], 42001)
        self.assertEqual(cleanup["remaining_group_member_ids"], [42002])
        self.assertEqual(cleanup["remaining_group_members"], 1)
        self.assertFalse(cleanup["group_exit_verified"])

        # A failed owned-child observer must not prevent the group observer finishing.
        error = self.api._Failure("deadline_exceeded")
        invoke, work, state = constructed_command(
            error, traced=False, group_mode="clears",
            wait_error=OSError(5, "Constructed leader wait failure"))
        with self.assertRaises(self.api._Failure) as caught:
            invoke()
        self.assertIs(caught.exception, error)
        self.assertEqual(len(state.waits), 2)
        self.assertEqual(len(state.group_observations), 3)
        saved = command_receipt_evidence(work, state)
        self.assertEqual(saved["diagnostic"], "deadline_exceeded")
        cleanup = saved["cleanup_failure"]
        self.assertEqual([row["stage"] for row in cleanup["errors"]], ["group_child_wait"])
        self.assertEqual(cleanup["unreaped_leader_pid"], 42001)
        self.assertEqual(cleanup["remaining_group_member_ids"], [])
        self.assertEqual(cleanup["remaining_group_members"], 0)
        self.assertTrue(cleanup["group_exit_verified"])

        for wait_error in (OSError(5, "Constructed wait failure"),
                           self.api._Failure("native_execution_failed")):
            with self.subTest(untraced_wait_error=type(wait_error).__name__):
                error = self.api._Failure("deadline_exceeded")
                invoke, work, state = constructed_command(error, traced=False, wait_error=wait_error)
                with self.assertRaises(self.api._Failure) as caught:
                    invoke()
                self.assertIs(caught.exception, error)
                self.assertEqual(state.waits, [os.WEXITED | os.WNOHANG | os.WNOWAIT] * 2)
                self.assertEqual(state.sleep_delays, [])
                saved = command_receipt_evidence(work, state)
                self.assertEqual(saved["status"], "FAIL")
                self.assertEqual(saved["diagnostic"], "deadline_exceeded")
                cleanup = saved["cleanup_failure"]
                self.assertFalse(cleanup["reaping_verified"])
                self.assertEqual(cleanup["unreaped_leader_pid"], 42001)
                self.assertIsNone(cleanup["remaining_tracee_ids"])
                self.assertEqual(cleanup["errors"], [{
                    "stage": "group_child_wait", "exception_type": type(wait_error).__name__,
                    "diagnostic": "native_execution_failed",
                    "errno": wait_error.errno if isinstance(wait_error, OSError) else None,
                }])

        for close_error in (OSError(5, "Constructed close failure"),
                            self.api._Failure("native_execution_failed"), None):
            for caller_except in (False, True):
                with self.subTest(successful_trace_close=type(close_error).__name__,
                                  caller_except=caller_except):
                    invoke, work, state = constructed_command(close_error=close_error)
                    caller_error = LookupError("Unrelated trace caller exception")

                    def invoke_with_caller():
                        if caller_except:
                            try:
                                raise caller_error
                            except LookupError:
                                return invoke()
                        return invoke()

                    if close_error is None:
                        saved = invoke_with_caller()
                        self.assertEqual(saved["status"], "PASS")
                        self.assertNotIn("cleanup_failure", saved)
                        self.assertNotIn("diagnostic", saved)
                    else:
                        with self.assertRaises(type(close_error)) as caught:
                            invoke_with_caller()
                        self.assertIs(caught.exception, close_error)
                        saved = command_receipt_evidence(work, state)
                        self.assertEqual(saved["status"], "FAIL")
                        self.assertEqual(saved["diagnostic"], "native_execution_failed")
                        self.assertEqual(saved["cleanup_failure"]["errors"], [{
                            "stage": "trace_close", "exception_type": type(close_error).__name__,
                            "diagnostic": "native_execution_failed",
                            "errno": close_error.errno if isinstance(close_error, OSError) else None,
                        }])
                    self.assertEqual(state.launches, 1)
                    self.assertEqual(getattr(caller_error, "__notes__", []), [])

        # A failed index retirement cannot replace an active command failure
        # or cancellation. Retirement remains mandatory after command success.
        for error in (self.api._Failure("deadline_exceeded"), KeyboardInterrupt(),
                      SystemExit(9), None):
            with self.subTest(index_retirement_after="success" if error is None else type(error).__name__):
                observed_rows, command_labels, retirement_attempts = [], [], []

                def retirement_resources(resources, workspace, deadline, profiles):
                    prefix = workspace / "retirement-index"
                    expected = {}
                    for suffix in self.api.INDEX_SUFFIXES:
                        data = b"constructed-index-member:" + suffix.encode("ascii")
                        member = Path(str(prefix) + suffix)
                        member.write_bytes(data)
                        member.chmod(0o400)
                        expected[suffix] = {"sha256": digest(data), "size_bytes": len(data)}
                    view = self.api._bind_index_view(prefix, workspace, expected, deadline)
                    executors = (os.memfd_create("unit-retirement-bwa"),
                                 os.memfd_create("unit-retirement-samtools"))
                    observed_rows.append((workspace, view, (*view.fds, view.parent_fd, *executors)))
                    return self.api._ObservedResources(CONTIGS, {}, {}, (), prefix, executors, view)

                def retirement_command(profiles, workspace, label, argv, deadline,
                                       kind="control", stdout_path=None, **kwargs):
                    command_labels.append(label)
                    self.assertEqual(label, "alignment")
                    if error is not None:
                        raise error
                    stdout_path.write_bytes(header(coordinate=False))
                    return stdout_path

                def deny_retirement(view):
                    retirement_attempts.append(view)
                    raise OSError("Constructed index retirement failure")

                with ExitStack() as stack:
                    stack.enter_context(patch.object(self.api, "_observe_resources",
                                                     side_effect=retirement_resources))
                    stack.enter_context(patch.object(self.api, "_command",
                                                     side_effect=retirement_command))
                    stack.enter_context(patch.object(self.api._IndexView, "retire",
                                                     new=deny_retirement))
                    stack.enter_context(patch.object(self.api, "_run_native",
                                                     side_effect=AssertionError("No native unit execution")))
                    normalization = stack.enter_context(patch.object(
                        self.api, "_normalize_sam_header",
                        side_effect=AssertionError("Retirement failure cannot reach normalization")))
                    promotion = stack.enter_context(patch.object(
                        self.api, "_promote",
                        side_effect=AssertionError("Retirement failure cannot promote")))
                    if isinstance(error, (KeyboardInterrupt, SystemExit)):
                        with self.assertRaises(type(error)) as caught:
                            self.api.align_paired_fastq(
                                r1, r2, bound_profile(r1, r2), execution_profile=execution_profile(),
                                resources=self.unused_resources())
                        self.assertIs(caught.exception, error)
                    else:
                        refused = self.api.align_paired_fastq(
                            r1, r2, bound_profile(r1, r2), execution_profile=execution_profile(),
                            resources=self.unused_resources())
                        self.assertFalse(refused.is_valid)
                        self.assertEqual(refused.artifacts, ())
                        diagnostic = "malformed_output" if error is None else "deadline_exceeded"
                        self.assertEqual(refused.to_dict()["canonical_payload"]["diagnostics"],
                                         [{"code": diagnostic}])
                        workspace = observed_rows[0][0]
                        self.assertEqual(json.loads((workspace / "result.json").read_text()),
                                         refused.to_dict())
                        self.assertEqual(json.loads((workspace / "terminal.json").read_text())["artifact_ids"], [])
                normalization.assert_not_called()
                promotion.assert_not_called()
                self.assertEqual(command_labels, ["alignment"])
                self.assertEqual(len(observed_rows), 1)
                self.assertTrue(retirement_attempts)
                self.assertTrue(observed_rows[0][1].closed)
                for fd in observed_rows[0][2]:
                    with self.assertRaises(OSError):
                        os.fstat(fd)
                view = observed_rows[0][1]
                view.directory.chmod(0o700)
                self.assertEqual({path.name for path in view.directory.iterdir()},
                                 set(view.link_identities))
                for name in view.link_identities:
                    link = view.directory / name
                    self.assertTrue(link.is_symlink())
                    link.unlink()
                view.directory.rmdir()

        def require_observed_sample_cadence(periodic, terminal, phases, call_count, final_phase):
            self.assertGreaterEqual(len(terminal), 1)
            self.assertEqual(call_count, len(phases))
            self.assertEqual(phases, ["periodic"] * len(periodic) + [final_phase] * len(terminal))
            # A terminal observation can occur between scheduled samples.
            for before, after in zip(periodic, periodic[1:]):
                self.assertGreaterEqual(after - before, 0.020)

        # Constructed observations cover a child that exits before either of
        # the first two periodic samples, while retaining the measured-gap gate.
        for periodic in ([], [100.0]):
            with self.subTest(constructed_periodic_samples=len(periodic)):
                require_observed_sample_cadence(
                    periodic, [101.0], ["periodic"] * len(periodic) + ["held_terminal"],
                    len(periodic) + 1, "held_terminal")
        with self.assertRaises(AssertionError):
            require_observed_sample_cadence(
                [100.0, 100.01], [101.0], ["periodic", "periodic", "held_terminal"], 3, "held_terminal")

        # Keep the refused and late-start cases inside the existing fixture
        # owner. The worker supplies the same pinned library as the product.
        def check_birth_custody(scenario):
            import resource

            self._outcome = None
            receipts = self.capture_command_receipts()
            work = self.work / ("birth-" + scenario)
            work.mkdir()
            clock_offset = 0.0
            status_channel, status_fd = None, None
            status_ready = False
            status_reads = []
            real_await = self.api._NativeChild.await_exec
            real_read = os.read
            real_select = self.api.selectors.DefaultSelector.select
            real_send = signal.pidfd_send_signal
            real_waitid = os.waitid
            real_wait = self.api._wait_terminal_pidfd
            real_loader = self.api._load_native_spawn
            observations, direct_signals, consumed = [], [], []

            with ExitStack() as stack:
                def checked_loader(owned, deadline):
                    spawn = real_loader(owned, deadline)

                    def checked_spawn(cwd, argv, env, stdin_fd, out, err, status, keep, count, result):
                        self.assertEqual(cwd, os.fsencode(work))
                        if scenario == "no-descriptor":
                            # All arguments and child pipes already exist. Only the
                            # kernel's new pidfd allocation is refused in this actor.
                            previous = resource.getrlimit(resource.RLIMIT_NOFILE)
                            try:
                                resource.setrlimit(resource.RLIMIT_NOFILE, (0, previous[1]))
                                rc = spawn(cwd, argv, env, stdin_fd, out, err, status, keep, count, result)
                            finally:
                                resource.setrlimit(resource.RLIMIT_NOFILE, previous)
                            self.assertEqual((rc, result[0], result[1]), (errno.EMFILE, -1, -1))
                            observations.append((rc, -1, -1))
                            return rc

                        # Force real child setup to fail at chdir, before setsid.
                        # The unchecked interpreter and scientific target cannot start.
                        rc = spawn(os.fsencode(work/"missing"), argv, env, stdin_fd, out, err, status,
                                   keep, count, result)
                        self.assertEqual(rc, 0)
                        pid, pin = result[0], result[1]
                        fields = Path(f"/proc/self/fdinfo/{pin}").read_text().splitlines()
                        self.assertEqual([int(v.split()[1]) for v in fields if v.startswith("Pid:")], [pid])
                        self.assertEqual(os.getpgid(pid), os.getpgrp())
                        witness = os.dup(pin)
                        stack.callback(os.close, witness)
                        observations.append((pid, pin, witness))
                        return rc
                    return checked_spawn

                def checked_send(fd, sig, info=None, flags=0):
                    self.assertEqual(fd, observations[0][1])
                    if sig:
                        self.assertEqual((sig, info, flags), (signal.SIGKILL, None, 0))
                        direct_signals.append(fd)
                    return real_send(fd, sig, info, flags)

                def checked_wait(fd, pid, flags):
                    self.assertEqual((pid, fd), observations[0][:2])
                    self.assertEqual(flags, os.WNOHANG)
                    row = real_wait(fd, pid, flags)
                    if row[0]:
                        consumed.append((row[0], os.waitstatus_to_exitcode(row[1]), row[2].ru_maxrss * 1024))
                    return row

                def check_peek(kind, pin, options):
                    self.assertEqual((kind, pin), (os.P_PIDFD, observations[0][1]))
                    return real_waitid(kind, pin, options)

                def observe_await(proc, deadline):
                    nonlocal status_channel, status_fd
                    status_channel = proc.exec_status
                    status_fd = status_channel.fileno()
                    return real_await(proc, deadline)

                def guarded_read(fd, size):
                    if status_channel is not None and not status_channel.closed and fd == status_fd:
                        self.assertTrue(status_ready, "Blocking exec-status read before readiness")
                        status_reads.append(size)
                    return real_read(fd, size)

                def stalled_readiness(selector, timeout=None):
                    nonlocal clock_offset, status_ready
                    if status_fd is None or status_fd not in selector.get_map():
                        return real_select(selector, timeout)
                    self.assertGreater(timeout, 0)
                    self.assertLessEqual(timeout, 5)
                    if scenario == "timeout":
                        clock_offset += timeout + 0.01
                        return []
                    ready = real_select(selector, timeout)
                    status_ready = any(key.fd == status_fd and events & self.api.selectors.EVENT_READ
                                       for key, events in ready)
                    return ready

                stack.enter_context(patch.object(self.api, "_load_native_spawn", new=checked_loader))
                stack.enter_context(patch.object(self.api, "time", SimpleNamespace(
                    monotonic=lambda: time.monotonic() + clock_offset, sleep=time.sleep)))
                stack.enter_context(patch.object(self.api._NativeChild, "await_exec", new=observe_await))
                stack.enter_context(patch.object(os, "read", new=guarded_read))
                stack.enter_context(patch.object(self.api.selectors.DefaultSelector, "select", new=stalled_readiness))
                stack.enter_context(patch.object(signal, "pidfd_send_signal", new=checked_send))
                stack.enter_context(patch.object(self.api, "_wait_terminal_pidfd", new=checked_wait))
                stack.enter_context(patch.object(os, "waitid", new=check_peek))
                stack.enter_context(patch.object(os, "pidfd_open", side_effect=AssertionError("Reopened child identity")))
                stack.enter_context(patch.object(os, "wait4", side_effect=AssertionError("Numeric pre-session wait")))
                stack.enter_context(patch.object(self.api, "_signal_group", side_effect=AssertionError("Inherited group")))
                stack.enter_context(patch.object(self.api, "_group_usage", side_effect=AssertionError("Inherited group scan")))
                diagnostic = {"no-descriptor":"executor_unavailable", "setup-error":"native_execution_failed",
                              "timeout":"deadline_exceeded"}[scenario]
                self.failure(diagnostic, lambda: self.api._run_native(
                    [sys.executable, "-I", "-c", "pass"], cwd=work, deadline=time.monotonic()+5,
                    limits=self.small_limits(), stdout_path=work/"out", stderr_path=work/"err"))
                self.assertEqual(len(observations), 1)
                receipt = self.command_receipt_evidence(work / "out.receipt.json", receipts)
                self.assertEqual((receipt["status"], receipt["diagnostic"]), ("FAIL", diagnostic))
                if scenario == "no-descriptor":
                    self.assertEqual((direct_signals, consumed), ([], []))
                    with self.assertRaises(ChildProcessError):
                        real_waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                else:
                    pid, pin, witness = observations[0]
                    self.assertEqual(direct_signals, [pin])
                    self.assertEqual(consumed, [(pid, receipt["exit_code"], receipt["final_maxrss_bytes"])])
                    self.assertNotEqual(receipt["exit_code"], 0)
                    self.assertEqual(status_reads, [] if scenario == "timeout" else [1])
                    self.assertTrue(status_channel.closed)
                    with self.assertRaises(ChildProcessError):
                        real_waitid(os.P_PIDFD, witness, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                    for fd in (pin, status_fd):
                        with self.assertRaises(OSError) as closed:
                            os.fstat(fd)
                        self.assertEqual(closed.exception.errno, errno.EBADF)

        if qualify_pinned_runtime:
            for scenario in ("no-descriptor", "setup-error", "timeout"):
                with self.subTest(birth_custody=scenario):
                    self.assertEqual(_run_fixture_watchdog(lambda: check_birth_custody(scenario), budget=10), ("pass", 0))

            library_name = self.api._NATIVE_SPAWN_LIBRARY
            approved = (self.api._native_spawn_directory()/library_name).read_bytes()
            self.assertEqual((len(approved), digest(approved)),
                             (self.api._NATIVE_SPAWN_SIZE, self.api._NATIVE_SPAWN_SHA256))
            for altered in (False, True):
                with self.subTest(altered_launcher=altered):
                    library_dir = self.work / ("changed-launcher" if altered else "missing-launcher")
                    library_dir.mkdir(mode=0o700)
                    if altered:
                        damaged = bytes([approved[0] ^ 1]) + approved[1:]
                        bad = library_dir/library_name
                        bad.write_bytes(damaged)
                        bad.chmod(0o500)
                    with ExitStack() as owned, patch.object(self.api, "_native_spawn_directory", return_value=library_dir), \
                            patch.object(ctypes, "CDLL", side_effect=AssertionError("Unverified library loaded")):
                        diagnostic = "executor_identity_mismatch" if altered else "executor_unavailable"
                        self.failure(diagnostic, lambda: self.api._load_native_spawn(owned, time.monotonic()+5))

        original_launch = self.api._launch_native
        original_wait4 = self.api.os.wait4
        original_group_descriptor_wait = self.api._wait_terminal_pidfd
        runner_pid = os.getpid()

        def live_leader_control(delayed_bootstrap):
            # An assertion in the child must propagate to its independent owner.
            self._outcome = None
            receipts = self.capture_command_receipts()
            self.assertNotEqual(os.getpid(), runner_pid)
            launched_pids, reaped_pids, failures = [], [], []
            periodic, terminal, phases, jitter = [], [], [], []
            held_terminal = False
            original_usage = self.api._group_usage
            original_waitid = os.waitid
            real_clock = time.monotonic
            supervisor_clock = threading.local()
            startup_phase = threading.local()
            startup_allowance = 8
            armed_at = [None]
            bootstrap_cutoffs = []
            original_await = self.api._NativeChild.await_exec

            def capture_launch(*args, **kwargs):
                launch_kwargs = dict(kwargs)
                if not delayed_bootstrap:
                    environment = dict(kwargs["env"])
                    incoming = float(environment["OMNIGENIS_NATIVE_DEADLINE"])
                    self.assertEqual(incoming, started + 1)
                    # The child has the bounded startup window plus the one
                    # second admitted only after the parent observes its ACK.
                    environment["OMNIGENIS_NATIVE_DEADLINE"] = repr(startup_cutoff + 1)
                    bootstrap_cutoffs.append((incoming, startup_cutoff + 1))
                    launch_kwargs["env"] = environment
                proc = original_launch(*args, **launch_kwargs)
                launched_pids.append(proc.pid)
                return proc

            def acknowledge_then_arm(proc, deadline):
                self.assertEqual(deadline, started + 1)
                startup_phase.awaiting = True
                try:
                    original_await(proc, startup_cutoff)
                    acknowledged = real_clock()
                    self.assertTrue(proc.bootstrap_ready)
                    self.assertLess(acknowledged, startup_cutoff, "Bootstrap ACK missed its startup window")
                    armed_at[0] = acknowledged
                finally:
                    startup_phase.awaiting = False

            original_descriptor_wait = self.api._wait_terminal_pidfd

            def capture_descriptor_wait(pin, pid, options):
                self.assertIsNone(armed_at[0], "Unexpected pre-ACK retirement after readiness")
                self.assertEqual(launched_pids, [pid])
                self.assertFalse(reaped_pids, "Consuming wait after final leader status")
                self.assertEqual(options, os.WNOHANG)
                result = original_descriptor_wait(pin, pid, options)
                if result[0]:
                    reaped_pids.append(result[0])
                return result

            def capture_wait4(pid, options):
                self.assertFalse(delayed_bootstrap, "Pre-ACK child requires its birth-handle wait")
                self.assertIsNotNone(armed_at[0], "Group wait preceded the bootstrap ACK")
                self.assertEqual(len(launched_pids), 1)
                self.assertEqual(pid, launched_pids[0])
                self.assertFalse(reaped_pids, "Consuming wait after final leader status")
                self.assertEqual(options, os.WNOHANG)
                result = original_wait4(pid, options)
                if result[0]:
                    reaped_pids.append(result[0])
                    self.assertEqual(reaped_pids, launched_pids)
                return result

            def observe_clock():
                now = real_clock()
                observed = (now if getattr(startup_phase, "awaiting", False)
                            else started + (now - armed_at[0]) if armed_at[0] is not None
                            else started if now < startup_cutoff
                            else started + 1 + (now - startup_cutoff))
                supervisor_clock.last = observed
                return observed

            def observe_waitid(kind, target, options):
                nonlocal held_terminal
                result = original_waitid(kind, target, options)
                if (result is not None and kind == os.P_PID and target in launched_pids
                        and options == os.WEXITED | os.WNOHANG | os.WNOWAIT):
                    self.assertEqual(result.si_pid, target)
                    held_terminal = True
                return result

            def observe_usage(pgid):
                self.assertEqual(launched_pids, [pgid])
                if not jitter:
                    time.sleep(0.010)
                    jitter.append(0.010)
                # The preceding supervisor timestamp controls the 25 ms gate.
                self.assertFalse(reaped_pids, "Numeric group scan after final leader status")
                phase = "held_terminal" if held_terminal else "periodic"
                phases.append(phase)
                (periodic if phase == "periodic" else terminal).append(supervisor_clock.last)
                return original_usage(pgid)

            bootstrap_work = self.work / "bootstrap-deadline"

            def run_command():
                try:
                    if delayed_bootstrap:
                        self.api._run_native(
                            [sys.executable, "-I", "-B", "-c", "raise SystemExit(0)"],
                            cwd=bootstrap_work, deadline=time.monotonic() + 1, limits=self.small_limits(wall=1),
                            stdout_path=bootstrap_work / "startup.stdout", stderr_path=bootstrap_work / "startup.stderr")
                    else:
                        command = ("import os,signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);"
                                   "os.write(1,b'x'*(512*1024));time.sleep(30)")
                        self.run_small(command, self.small_limits(wall=1))
                except BaseException as error:
                    failures.append(error)

            with ExitStack() as patches:
                if delayed_bootstrap:
                    bootstrap_work.mkdir()
                    delayed = "import time\ntime.sleep(30)\n" + self.api._NATIVE_BOOTSTRAP
                    patches.enter_context(patch.object(self.api, "_NATIVE_BOOTSTRAP", delayed))
                else:
                    patches.enter_context(patch.object(self.api.time, "monotonic", side_effect=observe_clock))
                    patches.enter_context(patch.object(self.api._NativeChild, "await_exec", new=acknowledge_then_arm))
                    patches.enter_context(patch.object(os, "waitid", side_effect=observe_waitid))
                    usage_calls = patches.enter_context(patch.object(self.api, "_group_usage", side_effect=observe_usage))
                launches = patches.enter_context(patch.object(self.api, "_launch_native", side_effect=capture_launch))
                patches.enter_context(patch.object(self.api.os, "wait4", side_effect=capture_wait4))
                patches.enter_context(patch.object(self.api, "_wait_terminal_pidfd", side_effect=capture_descriptor_wait))
                started = real_clock()
                startup_cutoff = started + startup_allowance
                caller = threading.Thread(target=run_command, daemon=True)
                try:
                    caller.start()
                    caller.join(8 if delayed_bootstrap else startup_allowance + 8)
                    self.assertFalse(caller.is_alive(), "Live leader supervisor exceeded its bounded join")
                except BaseException as error:
                    if caller.is_alive():
                        # Exit with the patches still installed. The independent
                        # watchdog owns any children left by this fixture process.
                        _fixture_exit_failure("live leader caller still active", error)
                    raise

                self.assertEqual(len(failures), 1)
                self.assertIsInstance(failures[0], self.api._Failure)
                self.assertEqual(failures[0].code, "deadline_exceeded")
                self.assertEqual(launches.call_count, 1)
                self.assertEqual(len(launched_pids), 1)
                self.assertEqual(reaped_pids, launched_pids)
                with self.assertRaises(ProcessLookupError):
                    os.kill(launched_pids[0], 0)
                if delayed_bootstrap:
                    self.assertIsNone(armed_at[0])
                    self.assertEqual(bootstrap_cutoffs, [])
                    self.assertEqual((bootstrap_work / "startup.stdout").read_bytes(), b"")
                    receipt = self.command_receipt_evidence(
                        bootstrap_work / "startup.stdout.receipt.json", receipts)
                    self.assertEqual(receipt["status"], "FAIL")
                    self.assertEqual(receipt["diagnostic"], "deadline_exceeded")
                else:
                    self.assertIsNotNone(armed_at[0], "Ordinary live leader never reached its bounded ACK")
                    self.assertLess(armed_at[0], startup_cutoff)
                    self.assertEqual(bootstrap_cutoffs, [(started + 1, startup_cutoff + 1)])
                    self.assertNotIn("preexec_fn", launches.call_args.kwargs)
                    self.assertLess(real_clock() - armed_at[0], 8)
                    self.assertLess(real_clock() - started, startup_allowance + 8)
                    self.assertEqual(jitter, [0.010])
                    require_observed_sample_cadence(periodic, terminal, phases, usage_calls.call_count, "held_terminal")

        if qualify_pinned_runtime:
            for delayed_bootstrap in (False, True):
                with self.subTest(live_leader_delayed_bootstrap=delayed_bootstrap):
                    outcome = _run_fixture_watchdog(lambda: live_leader_control(delayed_bootstrap))
                    self.assertEqual(outcome, ("pass", 0), "Live leader required watchdog intervention")

        # Ownership covers the wait syscall and retirement bookkeeping as one
        # critical section. A claimed but unretired group remains visible.
        case = self

        class FixtureGroupOwnership:
            def __init__(self, lock, signal_group, *, descriptor_wait=None):
                self.lock = lock
                self.signal_group = signal_group
                self.descriptor_wait = descriptor_wait
                self.rows = {}

            def _row(self, proc):
                row = self.rows[proc.pid]
                case.assertIs(row["process"], proc)
                return row

            def register(self, proc, owner, actor, *, cleaning=False):
                with self.lock:
                    case.assertNotIn(proc.pid, self.rows)
                    self.rows[proc.pid] = {
                        "process": proc, "owner": owner, "actor": actor,
                        "state": "CLEANING" if cleaning else "ACTIVE",
                        "leader_pin": None, "final_wait_started": False}
                    try:
                        self.rows[proc.pid]["leader_pin"] = os.pidfd_open(proc.pid)
                    except OSError:
                        # An unconsumed leader still reserves its group. Keep
                        # it registered even when a recovery pin is unavailable.
                        pass

            def active(self):
                with self.lock:
                    return tuple(row["process"] for row in self.rows.values()
                                 if row["state"] != "RETIRED")

            def retired_ids(self):
                with self.lock:
                    return {pid for pid, row in self.rows.items() if row["state"] == "RETIRED"}

            def is_retired(self, proc):
                with self.lock:
                    return self._row(proc)["state"] == "RETIRED"

            def claim(self, proc, owner):
                with self.lock:
                    row = self._row(proc)
                    if row["state"] in ("RETIRED", "UNPROVED"):
                        return False
                    actor = threading.current_thread()
                    if row["owner"] is not owner:
                        previous_actor = row["actor"]
                        # A bounded join must establish the previous actor has
                        # stopped before fallback can receive its ownership.
                        if previous_actor.ident is None or previous_actor.is_alive():
                            return False
                        row["owner"], row["actor"] = owner, actor
                    elif row["actor"] is not actor:
                        return False
                    row["state"] = "CLEANING"
                    return True

            def signal(self, proc, owner, signum):
                with self.lock:
                    row = self._row(proc)
                    if (row["state"] in ("RETIRED", "UNPROVED") or row["owner"] is not owner
                            or row["actor"] is not threading.current_thread() or row["final_wait_started"]):
                        return False
                    pin = row["leader_pin"]
                    if pin is None:
                        self._finish(row, "UNPROVED")
                        return False
                    try:
                        # A stale ACTIVE row cannot authorize a numeric signal.
                        # The retained descriptor must still name our waitable
                        # child, and that exact child must still own its group.
                        observed = os.waitid(os.P_PIDFD, pin, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                        verified = ((observed is None or observed.si_pid == proc.pid)
                                    and os.getpgid(proc.pid) == proc.pid)
                    except OSError:
                        verified = False
                    if not verified:
                        self._finish(row, "UNPROVED")
                        return False
                    try:
                        self.signal_group(proc.pid, signum)
                    except ProcessLookupError:
                        # An absent group is acceptable for SIGKILL cleanup,
                        # but cannot establish graceful signal delivery.
                        return signum == signal.SIGKILL
                    return True

            def lose_witness(self, proc):
                with self.lock:
                    row = self._row(proc)
                    case.assertIs(row["actor"], threading.current_thread())
                    self._finish(row, "UNPROVED")

            def _finish(self, row, state):
                row["state"] = state
                pin, row["leader_pin"] = row["leader_pin"], None
                if pin is not None:
                    os.close(pin)

            def final_wait_started(self, proc):
                with self.lock:
                    return self._row(proc)["final_wait_started"]

            def wait(self, proc, owner, target, wait_owned):
                with self.lock:
                    row = self._row(proc)
                    case.assertIs(row["owner"], owner, "Wait requires the exclusive ownership token")
                    case.assertIs(row["actor"], threading.current_thread(),
                                  "Wait requires the claimed cleanup actor")
                    if row["state"] == "RETIRED":
                        raise ChildProcessError("Owned fixture group is already retired")
                    case.assertNotEqual(row["state"], "UNPROVED", "Lost original group witness")
                    case.assertGreater(target, 0)
                    recovering = row["final_wait_started"]
                    if recovering:
                        case.assertEqual(target, proc.pid)
                        case.assertIsNotNone(row["leader_pin"], "Ambiguous final wait has no recovery pin")
                        try:
                            descriptor_wait = self.descriptor_wait or case.api._wait_terminal_pidfd
                            observed = descriptor_wait(row["leader_pin"], target, os.WNOHANG)
                        except ChildProcessError:
                            # The final wait consumed the original status. Its
                            # group was already drained before that wait.
                            self._finish(row, "RETIRED")
                            raise
                    else:
                        if target == proc.pid:
                            row["final_wait_started"] = True
                        observed = wait_owned()
                    if target == proc.pid:
                        if observed[0]:
                            case.assertEqual(observed[0], proc.pid)
                            proc.returncode = os.waitstatus_to_exitcode(observed[1])
                            self._finish(row, "RETIRED")
                        elif not recovering:
                            row["final_wait_started"] = False
                    return observed

        # A bootstrap can retire through its birth descriptor before wait4 is
        # ever called. That consuming observation retires the same registry row.
        token = object()
        proc = SimpleNamespace(pid=42008, returncode=None)
        registry = FixtureGroupOwnership(threading.RLock(), lambda *_: self.fail("Signal after retirement"))
        with patch.object(os, "pidfd_open", side_effect=lambda _: os.open(os.devnull, os.O_RDONLY)):
            registry.register(proc, token, threading.current_thread())
        pin = registry.rows[proc.pid]["leader_pin"]
        with patch.object(os, "wait4", side_effect=AssertionError("Descriptor retirement cannot use wait4")):
            observed = registry.wait(proc, token, proc.pid, lambda: (proc.pid, 73 << 8, None))
        self.assertEqual(observed, (proc.pid, 73 << 8, None))
        self.assertEqual(proc.returncode, 73)
        self.assertEqual(registry.active(), ())
        self.assertFalse(registry.claim(proc, object()))
        self.assertFalse(registry.signal(proc, token, signal.SIGKILL))
        with self.assertRaises(OSError):
            os.fstat(pin)

        for witness in ("missing", "consumed", "wrong-group", "wrong-pid", "running", "terminal"):
            with self.subTest(fallback_leader_witness=witness):
                token = object()
                proc = SimpleNamespace(pid=42009, returncode=None)
                signals = []
                registry = FixtureGroupOwnership(threading.RLock(), lambda *args: signals.append(args))
                opening = (OSError(errno.EMFILE, "No identity pin") if witness == "missing"
                           else lambda _: os.open(os.devnull, os.O_RDONLY))
                with patch.object(os, "pidfd_open", side_effect=opening):
                    registry.register(proc, token, threading.current_thread())
                pin = registry.rows[proc.pid]["leader_pin"]
                observed = (ChildProcessError("Original child already consumed") if witness == "consumed"
                            else None if witness == "running"
                            else SimpleNamespace(si_pid=proc.pid + (witness == "wrong-pid")))
                try:
                    self.assertTrue(registry.claim(proc, token))
                    with patch.object(os, "waitid", side_effect=[observed]) as wait, \
                            patch.object(os, "getpgid", return_value=proc.pid + (witness == "wrong-group")):
                        self.assertEqual(registry.signal(proc, token, signal.SIGKILL),
                                         witness in ("running", "terminal"))
                    self.assertEqual(signals, [(proc.pid, signal.SIGKILL)]
                                     if witness in ("running", "terminal") else [])
                    if witness == "missing":
                        wait.assert_not_called()
                    else:
                        wait.assert_called_once_with(os.P_PIDFD, pin, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                    self.assertEqual(registry.rows[proc.pid]["state"],
                                     "CLEANING" if witness in ("running", "terminal") else "UNPROVED")
                finally:
                    registry._finish(registry.rows[proc.pid], "UNPROVED")

        for interrupt_last_wait in (False, True):
            with self.subTest(fixture_pin_unavailable=True, interrupt_last_wait=interrupt_last_wait):
                token = object()
                proc = SimpleNamespace(pid=42006, returncode=None)
                registry = FixtureGroupOwnership(threading.RLock(), lambda *_: self.fail("Unexpected signal"))
                with patch.object(os, "pidfd_open", side_effect=OSError(errno.EMFILE, "No descriptor")):
                    registry.register(proc, token, threading.current_thread())
                self.assertEqual(registry.active(), (proc,))
                self.assertTrue(registry.claim(proc, token))
                if interrupt_last_wait:
                    def interrupted():
                        raise KeyboardInterrupt("Missing pin during ambiguous final wait")
                    with self.assertRaises(KeyboardInterrupt):
                        registry.wait(proc, token, proc.pid, interrupted)
                    with self.assertRaisesRegex(AssertionError, "no recovery pin"):
                        registry.wait(proc, token, proc.pid, lambda: self.fail("Unproven numeric wait"))
                    self.assertFalse(registry.signal(proc, token, self.api.signal.SIGKILL))
                    self.assertEqual(registry.active(), (proc,))
                    self.assertIsNone(proc.returncode)
                else:
                    registry.wait(proc, token, proc.pid, lambda: (proc.pid, 0))
                    self.assertEqual(registry.active(), ())
                    self.assertEqual(proc.returncode, 0)

        for consumed in (False, True):
            with self.subTest(ambiguous_final_fixture_wait=consumed):
                token = object()
                proc = SimpleNamespace(pid=42007, returncode=None)
                invalid_signal = lambda *_: self.fail("Signal or probe after the final wait started")
                registry = FixtureGroupOwnership(threading.RLock(), invalid_signal)
                with patch.object(os, "pidfd_open", side_effect=lambda _: os.open(os.devnull, os.O_RDONLY)):
                    registry.register(proc, token, threading.current_thread(), cleaning=True)
                first = KeyboardInterrupt("constructed final wait")
                def lost_return():
                    raise first
                with self.assertRaises(KeyboardInterrupt) as caught:
                    registry.wait(proc, token, proc.pid, lost_return)
                self.assertIs(caught.exception, first)
                self.assertFalse(registry.signal(proc, token, self.api.signal.SIGKILL))
                pin = registry.rows[proc.pid]["leader_pin"]
                def consume_pin(fd, target, flags):
                    self.assertEqual((fd,target,flags), (pin,proc.pid,os.WNOHANG))
                    if consumed:
                        raise ChildProcessError("Original fixture leader no longer waitable")
                    return proc.pid, 0, None
                with patch.object(self.api, "_wait_terminal_pidfd", side_effect=consume_pin, create=True):
                    if consumed:
                        with self.assertRaises(ChildProcessError):
                            registry.wait(proc, token, proc.pid, lambda: self.fail("A replacement must remain waitable"))
                    else:
                        registry.wait(proc, token, proc.pid, lambda: self.fail("Ambiguous numeric wait repeated"))
                self.assertTrue(registry.is_retired(proc))
                self.assertFalse(registry.signal(proc, token, self.api.signal.SIGKILL))
                self.assertEqual(proc.returncode, None if consumed else 0)
                with self.assertRaises(OSError):
                    os.fstat(pin)

        # No child or real signal is used in these constructed race probes.
        # The old snapshot must not acquire a claimed group, or act between
        # its last wait result and the same owner's retirement bookkeeping.
        for owner_kind in ("callback", "supervisor"):
            joined_tids = None
            with self.subTest(constructed_cleanup_owner=owner_kind):
                fake_proc = SimpleNamespace(pid=42001, returncode=None)
                owned_token, stale_token = object(), object()
                kernel_reaped, allow_retirement, fallback_started = (
                    threading.Event(), threading.Event(), threading.Event())
                fake_calls, owner_errors, stale_claims = [], [], []

                def fake_signal_group(pid, signum):
                    self.fail("A released numeric group must never be probed or signalled")

                fake_ownership = FixtureGroupOwnership(threading.RLock(), fake_signal_group)

                def constructed_last_wait():
                    fake_calls.append(("wait", fake_proc.pid))
                    kernel_reaped.set()
                    self.assertTrue(allow_retirement.wait(2), "Constructed retirement barrier expired")
                    return fake_proc.pid, 0

                def owned_wait_then_retire():
                    try:
                        fake_ownership.wait(fake_proc, owned_token, fake_proc.pid, constructed_last_wait)
                    except BaseException as error:
                        owner_errors.append(error)

                def stale_fallback():
                    try:
                        fallback_started.set()
                        claimed = fake_ownership.claim(fake_proc, stale_token)
                        stale_claims.append(claimed)
                        if claimed:
                            fake_ownership.signal(fake_proc, stale_token, self.api.signal.SIGKILL)
                            fake_ownership.wait(fake_proc, stale_token, fake_proc.pid, constructed_last_wait)
                    except BaseException as error:
                        owner_errors.append(error)

                owner_actor = threading.Thread(target=owned_wait_then_retire, daemon=True)
                fallback_actor = threading.Thread(target=stale_fallback, daemon=True)
                with patch.object(os, "pidfd_open", side_effect=lambda _: os.open(os.devnull, os.O_RDONLY)):
                    fake_ownership.register(
                        fake_proc, owned_token, owner_actor, cleaning=owner_kind == "callback")
                self.assertEqual(fake_ownership.active(), (fake_proc,))
                self.assertFalse(fake_ownership.claim(fake_proc, stale_token))
                self.assertFalse(fake_ownership.signal(fake_proc, stale_token, self.api.signal.SIGKILL))
                with self.assertRaises(AssertionError):
                    fake_ownership.wait(fake_proc, stale_token, fake_proc.pid, constructed_last_wait)
                self.assertEqual(fake_calls, [])
                try:
                    owner_actor.start()
                    self.assertTrue(kernel_reaped.wait(2), "Constructed last wait was not reached")
                    if fake_ownership.lock.acquire(blocking=False):
                        fake_ownership.lock.release()
                        self.fail("Owner released the registry lock at the last-wait barrier")
                    fallback_actor.start()
                    self.assertTrue(fallback_started.wait(2), "Constructed fallback did not start")
                finally:
                    allow_retirement.set()
                    if owner_actor.ident is not None:
                        owner_actor.join(2)
                    retire_by = time.monotonic() + 2
                    if fallback_actor.ident is not None:
                        fallback_actor.join(max(0, retire_by - time.monotonic()))
                self.assertFalse(owner_actor.is_alive())
                self.assertFalse(fallback_actor.is_alive())
                joined_tids = {owner_actor.native_id, fallback_actor.native_id}
                self.assertEqual(owner_errors, [])
                self.assertEqual(stale_claims, [False])
                self.assertEqual(fake_calls, [("wait", fake_proc.pid)])
                self.assertEqual(fake_proc.returncode, 0)
                self.assertEqual(fake_ownership.active(), ())
                self.assertEqual(fake_ownership.retired_ids(), {fake_proc.pid})
                self.assertFalse(fake_ownership.claim(fake_proc, stale_token))
                self.assertFalse(fake_ownership.signal(fake_proc, stale_token, self.api.signal.SIGKILL))
                with self.assertRaises(AssertionError):
                    fake_ownership.wait(fake_proc, stale_token, fake_proc.pid, constructed_last_wait)
                self.assertEqual(fake_calls, [("wait", fake_proc.pid)])

            # join() can finish before Linux removes the actor's task entry.
            # Keep the last join's deadline and wait only for this probe's actors.
            self.assertIsNotNone(joined_tids, "Both constructed actors must join before the watchdog")
            caller_tid = threading.get_native_id()
            while True:
                tasks = {int(tid) for tid in os.listdir("/proc/self/task")}
                remaining = retire_by - time.monotonic()
                if tasks == {caller_tid} and remaining > 0:
                    break
                detail = f"{owner_kind}: caller={caller_tid}, joined={sorted(joined_tids)}, observed={sorted(tasks)}"
                if caller_tid not in tasks or tasks - {caller_tid} - joined_tids:
                    self.fail(f"Unexpected kernel task set after joining fixture actors: {detail}")
                if remaining <= 0:
                    self.fail(f"Fixture task retirement was not confirmed within the last join's 2 s: {detail}")
                time.sleep(min(0.001, remaining))

        # Observe a real same-group descendant before arming the timeout and
        # after product cleanup. Fixture cleanup cannot satisfy the product proof.
        def observe_startup(caller_alive, ready, cutoff):
            while caller_alive() and time.monotonic() < cutoff:
                if ready():
                    observed_at = time.monotonic()
                    return observed_at if observed_at < cutoff else None
                time.sleep(0.01)
            return None

        for observed, accepted in ((7.99, True), (8.0, False), (8.01, False)):
            with self.subTest(fixture_ready_observed=observed):
                # The PID capture and file can become visible during the last poll.
                with patch.object(time, "monotonic", side_effect=(7.98, observed)):
                    actual = observe_startup(lambda: True, lambda: True, 8.0)
                self.assertEqual(actual, observed if accepted else None)
        with patch.object(time, "monotonic", return_value=8.0):
            self.assertIsNone(observe_startup(lambda: True, lambda: self.fail("Poll after cutoff"), 8.0))

        def live_owned_group(late_registration, group_number, *, graceful_control=False, force_leader_only=False):
            receipts = self.capture_command_receipts()
            with self.subTest(live_descendant_timeout=not late_registration and not graceful_control,
                              graceful_descendant_receipt=graceful_control,
                              late_launch_cleanup=late_registration, leader_only=force_leader_only):
                import ctypes

                libc = ctypes.CDLL(None, use_errno=True)
                libc.prctl.restype = ctypes.c_int
                libc.prctl.argtypes = (ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
                                      ctypes.c_ulong, ctypes.c_ulong)
                previous_subreaper = ctypes.c_int()
                self.assertEqual(libc.prctl(37, ctypes.addressof(previous_subreaper), 0, 0, 0), 0)
                self.assertIn(previous_subreaper.value, (0, 1))
                suffix = "-leader-only" if force_leader_only else ""
                group_work = self.work / f"live-descendant-{group_number}{suffix}"
                group_work.mkdir()
                group_pids_path = group_work / "pids.json"
                descendant_reaped_path = group_work / "descendant-reaped.json"
                group_processes, group_failures, group_results, created_pids = [], [], [], []
                terminal_observations = []
                fallback_signal_attempts, bootstrap_cutoffs = [], []
                registration_lock = threading.RLock()
                group_ownership = FixtureGroupOwnership(
                    registration_lock, os.killpg, descriptor_wait=original_group_descriptor_wait)
                supervisor_owner, callback_owner, fallback_owner = object(), object(), object()
                cleanup_started = [False]
                registration_done = threading.Event()
                pid_captured = threading.Event()
                release_registration = threading.Event()
                shutdown_started = threading.Event()
                graceful_requested = threading.Event()
                graceful_deliveries = []
                late_retirements, registration_expired = [], []
                retained_direct_birth = [None]
                descendant_caller = None
                subreaper_set = False
                armed_at = [None]
                bootstrap_wait = threading.local()
                original_group_await = self.api._NativeChild.await_exec
                observed_pids = None
                proved_descendant = None
                exact_descendant_exits = []
                group_capable = False
                original_send = signal.pidfd_send_signal

                def observe_signal(fd, sig, info=None, flags=0):
                    nonlocal group_capable
                    if sig == 0 and flags == self.api._PIDFD_SIGNAL_PROCESS_GROUP:
                        if force_leader_only:
                            raise OSError(errno.EINVAL, "fixture kernel supports only a leader pidfd")
                        result = original_send(fd, sig, info, flags)
                        group_capable = True
                        return result
                    return original_send(fd, sig, info, flags)

                class FixtureLaunchRetired(self.api._Failure):
                    """The fixture retired a launch before returning ownership."""

                retired_launch = FixtureLaunchRetired("native_execution_failed")
                descendant_handler = "signal.SIG_DFL" if graceful_control else "signal.SIG_IGN"
                descendant_code = (
                    "import os,signal,time;"
                    f"signal.signal(signal.SIGTERM,{descendant_handler});"
                    "print(os.getpid(),flush=True);time.sleep(30)")
                group_command = "\n".join((
                    "import json,os,signal,subprocess,sys,time",
                    "child=None",
                    "def publish(path,value):",
                    "    with open(path+'.pending','x',encoding='ascii') as stream:",
                    "        json.dump(value,stream,sort_keys=True)",
                    "        stream.flush();os.fsync(stream.fileno())",
                    "    os.replace(path+'.pending',path)",
                    "def reap_on_term(signum,frame):",
                    "    if child is not None:",
                    "        code=child.wait(timeout=5)",
                    "        publish(sys.argv[2],{'pid':child.pid,'returncode':code})",
                    "    raise SystemExit(0)",
                    "signal.signal(signal.SIGTERM,reap_on_term if sys.argv[5]=='graceful' else signal.SIG_IGN)",
                    "time.sleep(float(sys.argv[4]))",
                    "child=subprocess.Popen([sys.executable,'-I','-B','-c',sys.argv[3]],",
                    "                       stdin=subprocess.DEVNULL,stdout=subprocess.PIPE)",
                    "observed=int(child.stdout.readline())",
                    "child.stdout.close()",
                    "assert observed==child.pid and os.getpgid(child.pid)==os.getpgrp()",
                    "publish(sys.argv[1],{'leader':os.getpid(),'descendant':observed,",
                    "                     'pgid':os.getpgrp(),'ready_monotonic':time.monotonic()})",
                    "time.sleep(30)",
                ))

                def registered_processes():
                    return group_ownership.active()

                def signal_owned_group(proc, owner):
                    if group_ownership.signal(proc, owner, self.api.signal.SIGKILL):
                        fallback_signal_attempts.append(proc.pid)

                def reap_owned_group(proc, owner, end):
                    # The caller delivered SIGKILL before entering. Keep the
                    # leader waitable while its other terminal children drain.
                    options = os.WEXITED | os.WNOHANG | os.WNOWAIT
                    while time.monotonic() < end:
                        with registration_lock:
                            if group_ownership._row(proc)["state"] == "UNPROVED":
                                return False
                        if group_ownership.is_retired(proc):
                            return time.monotonic() < end
                        try:
                            target = proc.pid
                            if not group_ownership.final_wait_started(proc):
                                try:
                                    ready = os.waitid(os.P_PID, proc.pid, options)
                                except ChildProcessError:
                                    group_ownership.lose_witness(proc)
                                    return False
                                if ready is None:
                                    time.sleep(0.01)
                                    continue
                                members = self.api._group_usage(proc.pid)[2]
                                if proc.pid not in members:
                                    group_ownership.lose_witness(proc)
                                    return False
                                siblings = [pid for pid in members if pid != proc.pid]
                                if siblings:
                                    for candidate in siblings:
                                        if time.monotonic() >= end:
                                            return False
                                        try:
                                            ready = os.waitid(os.P_PID, candidate, options)
                                            if ready is not None and os.getpgid(candidate) == proc.pid:
                                                target = candidate
                                                break
                                        except (ChildProcessError, ProcessLookupError):
                                            continue
                                    else:
                                        time.sleep(0.01)
                                        continue
                            if time.monotonic() < end:
                                group_ownership.wait(proc, owner, target, lambda: os.waitpid(target, os.WNOHANG))
                                if group_ownership.is_retired(proc):
                                    return time.monotonic() < end
                        except (ChildProcessError, ProcessLookupError):
                            if not group_ownership.is_retired(proc):
                                time.sleep(0.01)
                    return False

                if late_registration:
                    for observed_at in (0.99, 1.0, 1.01):
                        with self.subTest(final_group_wait_returns_at=observed_at):
                            now = 0.0
                            fake = SimpleNamespace(pid=42007, returncode=None)

                            def final_wait(pid, flags):
                                nonlocal now
                                self.assertEqual((pid, flags), (fake.pid, os.WNOHANG))
                                now = observed_at
                                return pid, 0

                            with patch.object(group_ownership, "rows", {}), \
                                 patch.object(time, "monotonic", side_effect=lambda: now), \
                                 patch.object(os, "pidfd_open", side_effect=OSError(errno.EMFILE, "unavailable")), \
                                 patch.object(os, "waitid", return_value=SimpleNamespace(si_pid=fake.pid)), \
                                 patch.object(self.api, "_group_usage", return_value=(0, 0, [fake.pid])), \
                                 patch.object(os, "waitpid", side_effect=final_wait) as wait:
                                group_ownership.register(fake, callback_owner, threading.current_thread(), cleaning=True)
                                self.assertEqual(reap_owned_group(fake, callback_owner, 1.0), observed_at < 1.0)
                                self.assertTrue(group_ownership.is_retired(fake))
                                self.assertEqual(fake.returncode, 0)
                                self.assertFalse(group_ownership.signal(fake, callback_owner, signal.SIGKILL))
                                wait.assert_called_once_with(fake.pid, os.WNOHANG)

                def cleanup_owned_fixture():
                    cleanup_started[0] = True
                    with registration_lock:
                        shutdown_started.set()
                    if armed_at[0] is None:
                        armed_at[0] = time.monotonic()
                    release_registration.set()
                    if descendant_caller is not None and descendant_caller.ident is not None:
                        descendant_caller.join(8)
                        self.assertFalse(descendant_caller.is_alive(),
                                         "Owned supervisor exceeded bounded fixture cleanup")
                    self.assertIsNone(retained_direct_birth[0],
                                      "Supervisor left direct-child retirement unconfirmed")
                    # A stopped previous actor is required for every handoff.
                    # CLEANING entries are included here and in the final gate.
                    for proc in registered_processes():
                        self.assertTrue(group_ownership.claim(proc, fallback_owner),
                                        "Owned group still has an active cleanup owner")
                        signal_owned_group(proc, fallback_owner)
                        self.assertTrue(reap_owned_group(proc, fallback_owner, time.monotonic() + 2),
                                        "Owned live-control group was not fully reaped")
                    self.assertEqual(registered_processes(), (),
                                     "Unretired groups remain after bounded fixture cleanup")

                def capture_group_launch(*args, **kwargs):
                    # This live fixture has a separate bounded startup watchdog.
                    # Preserve the product's one-second supervisory cutoff while
                    # giving only this owned bootstrap the fixture startup cutoff.
                    launch_kwargs = dict(kwargs)
                    launch_environment = dict(kwargs["env"])
                    incoming_cutoff = float(launch_environment["OMNIGENIS_NATIVE_DEADLINE"])
                    self.assertEqual(incoming_cutoff, group_started + 1)
                    launch_environment["OMNIGENIS_NATIVE_DEADLINE"] = repr(fixture_startup_cutoff)
                    bootstrap_cutoffs.append((incoming_cutoff, fixture_startup_cutoff))
                    launch_kwargs["env"] = launch_environment
                    proc = original_launch(*args, **launch_kwargs)

                    def release_retired_birth():
                        # This wrapper sometimes completes custody before it
                        # can return. Release the supervisor's durable slot
                        # only after the wrapper's exact wait has succeeded.
                        birth_owner = kwargs["birth_owner"]
                        self.assertIs(birth_owner[0][0], proc)
                        birth_owner[0] = None

                    def finish_launch_ownership():
                        # Cleared custody records an exact retirement, including
                        # a late consuming wait. Otherwise the supervisor still
                        # needs this stack's original birth pidfd for recovery.
                        birth = kwargs["birth_owner"][0]
                        if birth is None:
                            proc.parent_ends.close()
                        else:
                            self.assertIs(birth[0], proc)
                            with registration_lock:
                                if proc.bootstrap_ready:
                                    row = group_ownership._row(proc)
                                    self.assertIs(row["owner"], callback_owner)
                                    self.assertIs(row["actor"], threading.current_thread())
                                    self.assertNotEqual(row["state"], "RETIRED")
                                    row["owner"] = supervisor_owner
                                else:
                                    # No bootstrap ACK was recorded and no grant
                                    # was issued. Keep direct-child custody separate.
                                    self.assertNotIn(proc.pid, group_ownership.rows)
                                    self.assertIsNone(retained_direct_birth[0])
                                    retained_direct_birth[0] = birth

                    def retire_launch_group(end):
                        try:
                            timely = reap_owned_group(proc, callback_owner, end)
                        finally:
                            if group_ownership.is_retired(proc):
                                release_retired_birth()
                        self.assertTrue(timely, "Launch group retirement missed its cutoff")

                    def retire_launch_child(end):
                        owner_exit = []
                        try:
                            timely_status = _fixture_finish_owner(proc.pid, end, owner_exit)
                        finally:
                            if owner_exit:
                                release_retired_birth()
                        self.assertIsNotNone(timely_status)

                    with registration_lock:
                        created_pids.append(proc.pid)
                        pid_captured.set()
                    if late_registration:
                        # This callback remains the launch owner until the delayed
                        # registration. Admit its real child through the product gate
                        # before waiting for that child's descendant to report ready.
                        pin = proc.signal_pin
                        try:
                            proc.child_ends.close()
                            proc.await_exec(fixture_startup_cutoff)
                            proc.authorize_start(pin, fixture_startup_cutoff)
                            if not release_registration.wait(10):
                                registration_expired.append(proc.pid)
                        except BaseException:
                            # No handle has reached the supervisor. Close the grant
                            # first and finish custody here, preserving the first error.
                            end = time.monotonic() + 2
                            with ExitStack() as retirement:
                                retirement.callback(registration_done.set)
                                _fixture_own_close(retirement, finish_launch_ownership, "launch channels")
                                if proc.bootstrap_ready:
                                    # A grant might already have been written. The
                                    # recorded bootstrap ACK proves setsid completed.
                                    with registration_lock:
                                        group_processes.append(proc)
                                        group_ownership.register(proc, callback_owner,
                                                                 threading.current_thread(), cleaning=True)
                                    _fixture_own_close(retirement, lambda: retire_launch_group(end),
                                                       "launch group wait")
                                    _fixture_own_close(retirement, lambda: signal_owned_group(
                                        proc, callback_owner), "launch group stop")
                                else:
                                    # No grant was attempted. Only this direct
                                    # child can exist and its birth pidfd is owned.
                                    _fixture_own_close(retirement, lambda: retire_launch_child(end),
                                                       "launch child wait")
                                    _fixture_own_close(retirement, lambda: signal.pidfd_send_signal(
                                        pin, signal.SIGKILL), "launch child stop")
                                _fixture_own_close(retirement, proc.start_owner.close, "launch start gate")
                                raise
                    with registration_lock:
                        closed = shutdown_started.is_set() or bool(registration_expired)
                        if not closed or proc.bootstrap_ready:
                            group_processes.append(proc)
                            group_ownership.register(
                                proc, callback_owner if closed else supervisor_owner,
                                threading.current_thread(), cleaning=closed)
                    if closed:
                        # The wrapper retains ownership of a launch completed
                        # after closure; it never returns an already-reaped Popen.
                        with ExitStack() as retirement:
                            retirement.callback(registration_done.set)
                            _fixture_own_close(retirement, finish_launch_ownership, "launch channels")
                            if not proc.bootstrap_ready:
                                # No grant was issued. Retire only the exact
                                # direct child, or return its intact birth custody.
                                end = time.monotonic() + 2
                                _fixture_own_close(retirement, lambda: retire_launch_child(end),
                                                   "launch child wait")
                                _fixture_own_close(retirement, lambda: signal.pidfd_send_signal(
                                    proc.signal_pin, signal.SIGKILL), "launch child stop")
                                _fixture_own_close(retirement, proc.start_owner.close, "launch start gate")
                                raise retired_launch
                            signal_owned_group(proc, callback_owner)
                            try:
                                retired = reap_owned_group(proc, callback_owner, time.monotonic() + 2)
                            finally:
                                if group_ownership.is_retired(proc):
                                    release_retired_birth()
                            late_retirements.append((proc.pid, retired))
                            self.assertTrue(retired, "Late launch retirement missed the cutoff")
                            raise retired_launch
                    registration_done.set()
                    return proc

                def observe_supervisor_signal_group(pid, signum):
                    with registration_lock:
                        proc = next((item for item in group_processes if item.pid == pid), None)
                        row = group_ownership.rows.get(pid)
                        if (proc is None or row is None or row["process"] is not proc
                                or not group_ownership.signal(proc, supervisor_owner, signum)):
                            # A refused signal must not let the supervisor mark
                            # the group killed before its protected wait.
                            raise self.api._Failure("native_execution_failed")

                def observe_owned_wait4(pid, options):
                    self.assertEqual(options, os.WNOHANG)
                    with registration_lock:
                        self.assertEqual(len(created_pids), 1)
                        leader = created_pids[0]
                        self.assertGreater(pid, 0, "Every consuming wait must select an owned child")
                        if pid != leader:
                            self.assertIsNotNone(proved_descendant)
                            self.assertEqual(pid, proved_descendant)
                            self.assertEqual(os.getpgid(pid), leader)
                        proc = next(proc for proc in group_processes if proc.pid == leader)
                        if pid == leader and not group_ownership.final_wait_started(proc):
                            # This fixture owns one family. Check that its
                            # children drained before the final status barrier.
                            self.assertEqual(self.api._group_usage(leader)[2], [leader])
                        observed = group_ownership.wait(
                            proc, supervisor_owner, pid, lambda: original_wait4(pid, options))
                        if observed[0]:
                            terminal_observations.append((observed[0], observed[1]))
                            if pid == proved_descendant:
                                self.assertEqual(observed[0], pid)
                                exact_descendant_exits.append(pid)
                        return observed

                def observe_owned_descriptor_wait(pin, pid, options):
                    self.assertEqual(options, os.WNOHANG)
                    with registration_lock:
                        self.assertEqual(created_pids, [pid])
                        if retained_direct_birth[0] is not None:
                            proc, birth_result = retained_direct_birth[0]
                            self.assertFalse(proc.bootstrap_ready)
                            self.assertEqual((pid, pin), (birth_result[0], birth_result[1]))
                            self.assertEqual((proc.pid, proc.signal_pin), (pid, pin))
                            self.assertNotIn(pid, group_ownership.rows)
                            observed = original_group_descriptor_wait(pin, pid, options)
                            if observed[0]:
                                self.assertEqual(observed[0], pid)
                                retained_direct_birth[0] = None
                        else:
                            proc = next(proc for proc in group_processes if proc.pid == pid)
                            observed = group_ownership.wait(
                                proc, supervisor_owner, pid,
                                lambda: original_group_descriptor_wait(pin, pid, options))
                        if observed[0]:
                            terminal_observations.append((observed[0], observed[1]))
                        return observed

                def await_group_bootstrap(proc, deadline):
                    self.assertIn(deadline, (group_started + 1, fixture_startup_cutoff))
                    self.assertIsNone(armed_at[0], "Supervisor clock armed before bootstrap ACK")
                    bootstrap_wait.active = True
                    try:
                        original_group_await(proc, fixture_startup_cutoff)
                        self.assertTrue(proc.bootstrap_ready)
                        self.assertLess(time.monotonic(), fixture_startup_cutoff,
                                        "Bootstrap ACK missed its real startup cutoff")
                    finally:
                        bootstrap_wait.active = False

                def supervisor_now():
                    if getattr(bootstrap_wait, "active", False):
                        return time.monotonic()
                    if (graceful_requested.is_set()
                            and threading.current_thread() is descendant_caller):
                        graceful_requested.clear()
                        delivered = False
                        try:
                            observe_supervisor_signal_group(created_pids[0], signal.SIGTERM)
                            delivered = True
                        finally:
                            graceful_deliveries.append(delivered)
                    armed = armed_at[0]
                    return (group_started if armed is None
                            else group_started + time.monotonic() - armed)

                def run_descendant_group():
                    try:
                        group_results.append(self.api._run_native(
                            [sys.executable, "-I", "-B", "-c", group_command,
                             str(group_pids_path), str(descendant_reaped_path), descendant_code,
                             "0" if late_registration or graceful_control else "2.05",
                             "graceful" if graceful_control else "forced"],
                            cwd=group_work, deadline=group_started + 1,
                            limits=self.small_limits(wall=1),
                            stdout_path=group_work / "group.stdout",
                            stderr_path=group_work / "group.stderr"))
                    except BaseException as error:
                        group_failures.append(error)

                try:
                    # Startup has its own real-time watchdog. The graceful
                    # control keeps the supervisor clock unarmed throughout.
                    self.assertEqual(libc.prctl(36, 1, 0, 0, 0), 0)
                    subreaper_set = True
                    group_started = time.monotonic()
                    fixture_startup_cutoff = group_started + 8
                    fixture_bootstrap = self.api._NATIVE_BOOTSTRAP
                    if not late_registration and not graceful_control:
                        # Constructed pre-exec latency exceeds the product's
                        # unarmed one-second clock without weakening that clock.
                        # This fixture delays target exec after the explicit ACK and
                        # start grant; bootstrap acknowledgement has its own cutoff.
                        fixture_bootstrap = fixture_bootstrap.replace(
                            "cpu,address_space,cpu_seconds,file_bytes=map(int,sys.argv[1:5])\n",
                            "time.sleep(1.2)\ncpu,address_space,cpu_seconds,file_bytes=map(int,sys.argv[1:5])\n", 1)
                    descendant_caller = threading.Thread(target=run_descendant_group, daemon=True)
                    with patch.object(self.api, "_launch_native", side_effect=capture_group_launch), \
                            patch.object(self.api, "_NATIVE_BOOTSTRAP", fixture_bootstrap), \
                            patch.object(self.api._NativeChild, "await_exec", new=await_group_bootstrap), \
                            patch.object(self.api, "_signal_group", new=observe_supervisor_signal_group), \
                            patch.object(self.api.os, "wait4", side_effect=observe_owned_wait4), \
                            patch.object(self.api, "_wait_terminal_pidfd", side_effect=observe_owned_descriptor_wait), \
                            patch.object(signal, "pidfd_send_signal", side_effect=observe_signal), \
                            patch.object(self.api, "time", SimpleNamespace(
                                monotonic=supervisor_now, sleep=time.sleep)), \
                            ExitStack() as group_cleanup:
                        # Run bounded cleanup before withdrawing the supervisor
                        # observer; every possible waiter retains the same registry.
                        group_cleanup.callback(cleanup_owned_fixture)
                        descendant_caller.start()
                        def group_ready():
                            return (group_pids_path.exists() and pid_captured.is_set()
                                    and (late_registration or registration_done.is_set()))

                        ready_observed_at = observe_startup(
                            descendant_caller.is_alive, group_ready, fixture_startup_cutoff)
                        self.assertIsNotNone(ready_observed_at, "Owned group readiness was not observed before cutoff")
                        observed_pids = json.loads(group_pids_path.read_text())
                        self.assertEqual(bootstrap_cutoffs, [(group_started + 1, fixture_startup_cutoff)])
                        self.assertLess(observed_pids["ready_monotonic"], fixture_startup_cutoff)
                        with registration_lock:
                            self.assertEqual(len(created_pids), 1)
                            leader_pid = created_pids[0]
                        descendant_pid = observed_pids["descendant"]
                        self.assertEqual(observed_pids["leader"], leader_pid)
                        self.assertEqual(observed_pids["pgid"], leader_pid)
                        self.assertNotEqual(descendant_pid, leader_pid)
                        self.assertGreater(descendant_pid, 0)
                        self.assertEqual(os.getpgid(descendant_pid), leader_pid)
                        os.kill(descendant_pid, 0)
                        with registration_lock:
                            proved_descendant = descendant_pid
                        if late_registration:
                            self.assertFalse(registration_done.is_set())
                            self.assertEqual(registered_processes(), ())
                        else:
                            self.assertTrue(registration_done.is_set())
                            self.assertEqual(len(registered_processes()), 1)
                            if graceful_control:
                                # This explicit graceful control has no deadline
                                # race with a supervisor SIGKILL escalation.
                                graceful_requested.set()
                                descendant_caller.join(8)
                                self.assertFalse(descendant_caller.is_alive())
                                self.assertEqual(graceful_deliveries, [True],
                                                 "Graceful shutdown was not delivered by its owning supervisor")
                                self.assertEqual(group_failures, [])
                                self.assertEqual(len(group_results), 1)
                                self.assertEqual(group_results[0]["status"], "PASS")
                                reaped_child = json.loads(descendant_reaped_path.read_text())
                                self.assertEqual(reaped_child, {
                                    "pid": descendant_pid, "returncode": -self.api.signal.SIGTERM})
                            else:
                                self.assertGreaterEqual(observed_pids["ready_monotonic"] - group_started, 2.0)
                                armed_at[0] = time.monotonic()
                                descendant_caller.join(8)
                                self.assertFalse(descendant_caller.is_alive())
                                self.assertLess(time.monotonic() - armed_at[0], 8)
                                self.assertEqual(group_results, [])
                                self.assertEqual(len(group_failures), 1)
                                self.assertIsInstance(group_failures[0], self.api._Failure)
                                self.assertEqual(group_failures[0].code, "deadline_exceeded")
                                self.assertFalse(descendant_reaped_path.exists())
                                descendant_statuses = [status for pid, status in terminal_observations
                                                       if pid == descendant_pid]
                                # Only the supervisor observer may supply this
                                # reap proof. Fixture cleanup stays in finally.
                                self.assertEqual(len(descendant_statuses), 1)
                                self.assertTrue(os.WIFSIGNALED(descendant_statuses[0]))
                                self.assertEqual(os.WTERMSIG(descendant_statuses[0]), self.api.signal.SIGKILL)
                                self.assertEqual(exact_descendant_exits, [descendant_pid])
                            leader_statuses = [os.waitstatus_to_exitcode(status) for pid, status in terminal_observations
                                               if pid == leader_pid]
                            self.assertEqual(leader_statuses, [0 if graceful_control else -signal.SIGKILL])
                            # Both absence checks precede all fixture fallback signals.
                            for exited_pid in (leader_pid, descendant_pid):
                                with self.assertRaises(ProcessLookupError):
                                    os.kill(exited_pid, 0)
                            self.assertIn(leader_pid, group_ownership.retired_ids())
                            self.assertEqual(registered_processes(), ())
                            group_receipt = self.command_receipt_evidence(
                                group_work / "group.stdout.receipt.json", receipts)
                            self.assertEqual(group_receipt["status"], "PASS" if graceful_control else "FAIL")
                            self.assertNotIn("cleanup_failure", group_receipt)
                            if not graceful_control:
                                self.assertEqual(group_receipt["diagnostic"], "deadline_exceeded")
                                self.assertEqual(group_receipt["exit_code"], -self.api.signal.SIGKILL)
                finally:
                    try:
                        if not cleanup_started[0]:
                            cleanup_owned_fixture()
                    finally:
                        if subreaper_set:
                            self.assertEqual(libc.prctl(36, previous_subreaper.value, 0, 0, 0), 0)
                            restored_subreaper = ctypes.c_int()
                            self.assertEqual(libc.prctl(37, ctypes.addressof(restored_subreaper), 0, 0, 0), 0)
                            self.assertEqual(restored_subreaper.value, previous_subreaper.value)
                self.assertEqual(registration_expired, [])
                self.assertEqual(registered_processes(), ())
                self.assertEqual(group_ownership.retired_ids(), {observed_pids["leader"]})
                if not late_registration:
                    self.assertEqual(fallback_signal_attempts, [])
                if late_registration:
                    self.assertEqual(late_retirements, [(observed_pids["leader"], True)])
                    self.assertEqual(group_results, [])
                    self.assertEqual(len(group_failures), 1)
                    self.assertIs(group_failures[0], retired_launch)
                    retired_receipt = self.command_receipt_evidence(
                        group_work / "group.stdout.receipt.json", receipts)
                    self.assertEqual(retired_receipt["status"], "FAIL")
                    self.assertEqual(retired_receipt["diagnostic"], "native_execution_failed")
                    self.assertNotIn("cleanup_failure", retired_receipt)
                    for exited_pid in (observed_pids["leader"], observed_pids["descendant"]):
                        with self.assertRaises(ProcessLookupError):
                            os.kill(exited_pid, 0)
                return group_capable

        if qualify_pinned_runtime:
            for late_registration, graceful_control in ((False, True), (False, False), (True, False)):
                self.counter += 1
                group_number = self.counter

                check_leader_only = not late_registration and not graceful_control

                def actor():
                    # Assertions in the forked actor must reach the watchdog;
                    # unittest's parent result object cannot cross this boundary.
                    self._outcome = None
                    group_capable = live_owned_group(late_registration, group_number, graceful_control=graceful_control)
                    if group_capable and check_leader_only:
                        self.assertFalse(live_owned_group(False, group_number, force_leader_only=True))

                # Each route has its own startup and post-arm cutoffs. The outer
                # watchdog also allows time to retire the fixture for each route.
                watchdog_budget = 24 * (2 if check_leader_only else 1)
                outcome, recovered = _run_fixture_watchdog(actor, budget=watchdog_budget)
                self.assertEqual((outcome, recovered), ("pass", 0),
                                 "Fixture watchdog intervened; product cleanup was not proved")


        # Constructor failure is a required-binding refusal before child creation.
        with patch.object(self.api, "_RuntimeTrace",
                          side_effect=self.api._Failure("executor_unavailable")), \
                patch.object(self.api, "_launch_native") as launch:
            self.failure("executor_unavailable",
                         lambda: self.run_runtime_fixture(failure_guard, label="trace-constructor"))
        launch.assert_not_called()
        constructor_path = self.work / f"trace-constructor-{self.counter}" / "child.stdout.receipt.json"
        constructor_refusal = json.loads(constructor_path.read_text())
        self.assertEqual(constructor_refusal["status"], "FAIL")
        self.assertEqual(constructor_refusal["runtime_binding"]["status"], "FAIL")
        self.assertFalse(constructor_refusal["runtime_binding"]["complete"])

        # The complete startup image set is required before any clone.
        # These controls construct the clone boundary; they do not claim
        # that the tiny true command creates threads.
        trace = self.api._RuntimeTrace(failure_guard, time.monotonic() + 10)
        self.addCleanup(trace.close)
        trace.seen = set(trace.expected) - {"libc.so.6"}
        self.failure("executor_identity_mismatch", lambda: trace._entry(12345, 56, (0, 0, 0, 0, 0, 0)))
        self.assertFalse(trace.threaded)
        trace.seen = set(trace.expected)
        self.failure("executor_identity_mismatch",
                     lambda: trace._entry(12345, 56, (0x00800000, 0, 0, 0, 0, 0)))
        self.assertFalse(trace.threaded)
        trace._entry(12345, 56, (0, 0, 0, 0, 0, 0))
        self.assertTrue(trace.threaded)
        self.failure("executor_identity_mismatch",
                     lambda: trace._entry(12345, 9, (0, 4096, 5, 2, failure_guard.executable_fd, 0)))
        self.failure("executor_identity_mismatch",
                     lambda: trace._entry(12345, 10, (4096, 4096, 5, 0, 0, 0)))
        self.failure("executor_identity_mismatch",
                     lambda: trace._entry(12345, 59, (0, 0, 0, 0, 0, 0)))

        # Construct a queued clone event at cleanup. The child must be
        # discovered and reaped even though ordinary draining never saw it.
        cleanup = self.api._RuntimeTrace(failure_guard, time.monotonic() + 10)
        self.addCleanup(cleanup.close)
        parent_tid, child_tid = 12345, 12346
        cleanup.start(parent_tid)
        cleanup.initial = True
        queued = [
            (parent_tid, (3 << 16) | (self.api.signal.SIGTRAP << 8) | 0x7f, None),
            (child_tid, (self.api.signal.SIGSTOP << 8) | 0x7f, None),
            (parent_tid, self.api.signal.SIGKILL, None),
            (child_tid, self.api.signal.SIGKILL, None),
        ]
        killed = set()

        def observe(idtype, tid, options):
            self.assertTrue(options & cleanup._WALL)
            self.assertTrue(options & os.WNOHANG)
            if idtype == os.P_PGID:
                self.assertEqual(tid, parent_tid)
                self.assertTrue(options & os.WNOWAIT)
            elif idtype == os.P_PIDFD:
                self.assertEqual(tid, 71)
                tid = child_tid
            else:
                self.assertEqual(idtype, os.P_PID)
            for i, (pid, status, _) in enumerate(queued):
                if idtype != os.P_PGID and tid != pid:
                    continue
                stopped = os.WIFSTOPPED(status)
                if not (options & (os.WSTOPPED if stopped else os.WEXITED)):
                    continue
                if not options & os.WNOWAIT:
                    self.assertTrue(stopped or idtype == os.P_PIDFD)
                    queued.pop(i)
                return SimpleNamespace(si_pid=pid, si_code=os.CLD_TRAPPED if stopped else os.CLD_KILLED,
                                       si_status=status >> 8 if stopped else signal.SIGKILL)
            return None

        def queued_wait(tid, options):
            self.assertTrue(options & cleanup._WALL)
            self.assertIn(tid, (parent_tid, child_tid))
            for i, (pid, status, _) in enumerate(queued):
                if tid == pid:
                    if tid == parent_tid:
                        self.assertFalse(os.WIFSTOPPED(status))
                        self.assertEqual({entry[0] for entry in queued}, {parent_tid})
                    return queued.pop(i)
            return (0, 0, None)

        def group_usage(pgid):
            self.assertEqual(pgid, parent_tid)
            self.assertIn(parent_tid, [r[0] for r in queued])
            return (0, 0, sorted({r[0] for r in queued}))

        def task_ids(path):
            self.assertEqual(path, f"/proc/{child_tid}/task")
            return [str(child_tid)]

        def fence(pgid, sig):
            self.assertEqual((pgid, sig), (parent_tid, signal.SIGKILL))
            self.assertIn(parent_tid, [r[0] for r in queued])

        def cleanup_ptrace(request, tid, addr=0, data=0):
            if request == 0x4201:
                cleanup.ctypes.cast(data, cleanup.ctypes.POINTER(cleanup.ctypes.c_ulong)).contents.value = child_tid
            return 0

        with patch.object(self.api.os, "waitid", side_effect=observe), \
                patch.object(Path, "read_text", return_value=f"Tgid:\t{child_tid}\n"), \
                patch.object(self.api.os, "pidfd_open", return_value=71), \
                patch.object(self.api.os, "getpgid", return_value=parent_tid), \
                patch.object(self.api.os, "close"), \
                patch.object(self.api, "_group_usage", side_effect=group_usage), \
                patch.object(self.api.os, "listdir", side_effect=task_ids), \
                patch.object(self.api, "_signal_group", side_effect=fence), \
                patch.object(self.api.os, "kill", side_effect=lambda tid, sig: killed.add(tid)), \
                patch.object(self.api.os, "wait4", side_effect=queued_wait), \
                patch.object(cleanup, "_ptrace", side_effect=cleanup_ptrace):
            cleanup.kill_and_reap()
        self.assertEqual(cleanup.tids, set())
        self.assertEqual(killed, {parent_tid, child_tid})
        self.assertFalse(queued)

        # SIGKILL may erase the parent creation event. Scoped group reaping
        # must still consume the otherwise unknown child's terminal status.
        lost_event = self.api._RuntimeTrace(failure_guard, time.monotonic() + 10)
        self.addCleanup(lost_event.close)
        lost_event.start(parent_tid)
        queued.extend([(parent_tid, self.api.signal.SIGKILL, None),
                       (child_tid, self.api.signal.SIGKILL, None)])
        killed.clear()
        with patch.object(self.api.os, "waitid", side_effect=observe), \
                patch.object(Path, "read_text", return_value=f"Tgid:\t{child_tid}\n"), \
                patch.object(self.api.os, "pidfd_open", return_value=71), \
                patch.object(self.api.os, "getpgid", return_value=parent_tid), \
                patch.object(self.api.os, "close"), \
                patch.object(self.api, "_group_usage", side_effect=group_usage), \
                patch.object(self.api.os, "listdir", side_effect=task_ids), \
                patch.object(self.api, "_signal_group", side_effect=fence), \
                patch.object(self.api.os, "kill", side_effect=lambda tid, sig: killed.add(tid)), \
                patch.object(self.api.os, "wait4", side_effect=queued_wait):
            lost_event.kill_and_reap()
        self.assertFalse(queued)
        self.assertFalse(lost_event.tids)
        self.assertEqual(lost_event.owned_tids, {parent_tid, child_tid})
        # The final wait released the original group. A new waitable child
        # with the same numeric leader ID belongs to an unrelated session.
        queued.append((parent_tid, 0, None))
        with patch.object(self.api.os, "wait4", side_effect=queued_wait) as final_wait, \
                patch.object(self.api.os, "waitid", side_effect=observe) as final_peek:
            lost_event.kill_and_reap(time.monotonic() - 1)
        final_wait.assert_not_called()
        final_peek.assert_not_called()
        self.assertEqual(queued, [(parent_tid, 0, None)])
        self.assertEqual(lost_event.leader_exit, -signal.SIGKILL)
        # SIGKILL can replace a peeked trace stop before WSTOPPED consumes
        # it. Only the subsequent terminal observation can release the leader.
        switching = self.api._RuntimeTrace(failure_guard, time.monotonic() + 10)
        self.addCleanup(switching.close)
        switching.start(parent_tid)
        terminal_usage = object()
        wait_flags = os.WNOHANG | switching._WALL
        transitions = [SimpleNamespace(si_code=os.CLD_TRAPPED), ChildProcessError(),
                       SimpleNamespace(si_code=os.CLD_KILLED)]
        with patch.object(os, "waitid", side_effect=transitions) as waitid, \
                patch.object(self.api, "_group_usage", return_value=(0, 0, [parent_tid])) as census, \
                patch.object(self.api, "_signal_group") as kill_group, \
                patch.object(os, "wait4", return_value=(parent_tid, signal.SIGKILL, terminal_usage)) as last:
            self.assertEqual(switching._wait_owned(parent_tid, wait_flags), (0, 0, None))
            self.assertFalse(switching.leader_wait_started)
            last.assert_not_called()
            self.assertEqual(switching._wait_owned(parent_tid, wait_flags), (parent_tid, signal.SIGKILL, terminal_usage))
            with self.assertRaises(self.api._Failure):
                switching._wait_owned(-parent_tid, wait_flags)
        peek_flags = wait_flags | os.WSTOPPED | os.WEXITED | os.WNOWAIT
        self.assertEqual([call.args for call in waitid.call_args_list],
                         [(os.P_PID, parent_tid, peek_flags), (os.P_PID, parent_tid, wait_flags | os.WSTOPPED),
                          (os.P_PID, parent_tid, peek_flags)])
        last.assert_called_once_with(parent_tid, wait_flags)
        kill_group.assert_called_once_with(parent_tid, signal.SIGKILL)
        self.assertEqual(census.call_count, 2)
        for is_thread in (False, True):
            for in_group in (False, True):
                with self.subTest(discovered_thread=is_thread, original_group=in_group):
                    probe = self.api._RuntimeTrace.__new__(self.api._RuntimeTrace)
                    probe.leader, probe.leader_exit, probe.tids = parent_tid, None, {parent_tid}
                    flags = os.WNOHANG | probe._WALL
                    tgid = child_tid - 1 if is_thread else child_tid
                    status = f"Tgid:\t{tgid}\nTracerPid:\t{threading.get_native_id()}\n"
                    reports = []

                    def waitid(kind, ident, opts):
                        self.assertEqual((kind, ident), (os.P_PID, child_tid) if is_thread else (os.P_PIDFD, 71))
                        self.assertEqual(bool(opts & probe._WNOTHREAD), is_thread)
                        reports.append(bool(opts & os.WNOWAIT))
                        return SimpleNamespace(si_pid=child_tid, si_code=os.CLD_KILLED, si_status=signal.SIGKILL)

                    with patch.object(Path, "read_text", return_value=status), \
                            patch.object(os, "pidfd_open", return_value=71) as opened, patch.object(os, "close") as closed, \
                            patch.object(os, "getpgid", return_value=parent_tid if in_group else parent_tid+3), \
                            patch.object(os, "waitid", side_effect=waitid):
                        row = probe._wait_discovered(child_tid, flags, lambda: True)
                    self.assertEqual(row, (child_tid, signal.SIGKILL, None) if in_group else (0, 0, None))
                    self.assertEqual(reports, [True, False] if in_group else [True])
                    self.assertEqual((opened.call_count, closed.call_count), (0, 0) if is_thread else (1, 1))

        for syscall in (109, 112):
            self.failure("executor_identity_mismatch",
                         lambda syscall=syscall: trace._entry(12345, syscall, (0, 0, 0, 0, 0, 0)))

    def test_t15_bai_accounting_and_indexed_stream_must_match(self):
        # One reference, three adjacent records and one linear window. A
        # repeated chunk and ties on either endpoint are valid BAI entries.
        index = self.work / "bounded-chunks.bai"
        spans = [(start, start + 8, 0, 1, 1, 0, None) for start in (8, 16, 24)]

        def write_chunks(chunks):
            index.write_bytes(
                b"BAI\x01" + struct.pack("<IIII", 1, 2, 0, len(chunks))
                + b"".join(struct.pack("<QQ", *chunk) for chunk in chunks)
                + struct.pack("<IIQQQQIQ", 37450, 2, 8, 32, 3, 0, 1, 8))

        def validate_chunks(deadline):
            self.api._validate_bai(index, [("ref", 16384)], {0: (0, 32)}, spans,
                                   {8, 16, 24, 32}, 0, deadline)

        ordered = [(8, 16), (8, 24), (8, 24), (16, 24), (16, 32)]
        write_chunks(ordered)
        validate_chunks(time.monotonic() + 10)
        # The initial index read has its own live spans and open-file budget.
        for headroom in (4, self.api.MAX_PARENT_RSS):
            with self.subTest(initial_bai_headroom=headroom), index.open("rb") as stream, \
                    patch.object(stream, "read", wraps=stream.read) as read, \
                    patch.object(self.api, "_open_read", return_value=stream), \
                    patch.object(self.api, "_rss", return_value=self.api.MAX_PARENT_RSS - headroom):
                if headroom == 4:
                    self.failure("resource_limit_exceeded", lambda: validate_chunks(time.monotonic() + 10))
                    read.assert_not_called()
                else:
                    validate_chunks(time.monotonic() + 10)
                    read.assert_called_once_with(index.stat().st_size)
        for label, inverted in (("end within tied start", [(8, 24), (8, 16), (16, 32)]),
                                ("start", [(16, 32), (8, 24)])):
            with self.subTest(chunk_order=label):
                write_chunks(inverted)
                self.failure("index_validation_failed", lambda: validate_chunks(time.monotonic() + 10))

        # Expire the existing time or RSS allowance during a small, valid bin.
        # A check only after the bin would produce the same error too late.
        chunks = [(8, 32)] * 300
        write_chunks(chunks)
        original_u64 = self.api._BinaryReader.u64
        for limit in ("deadline_exceeded", "resource_limit_exceeded"):
            with self.subTest(chunk_budget=limit):
                reads = 0

                def counted_u64(reader):
                    nonlocal reads
                    reads += 1
                    return original_u64(reader)

                def clock():
                    return 2.0 if reads >= 10 and limit == "deadline_exceeded" else 0.0

                def rss():
                    return self.api.MAX_PARENT_RSS + 1 if reads >= 10 and limit == "resource_limit_exceeded" else 0

                with patch.object(self.api._BinaryReader, "u64", counted_u64), \
                     patch.object(self.api.time, "monotonic", side_effect=clock), \
                     patch.object(self.api, "_rss", side_effect=rss):
                    self.failure(limit, lambda: validate_chunks(1.0))
                self.assertGreaterEqual(reads, 10)
                self.assertLess(reads, 2 * len(chunks), "Entire bin consumed after the limit changed")

        r1, r2 = fixture_pair()
        snapshot = self.snapshot(r1, r2)
        paths, _ = self.vectors(record_vectors(r1, r2))
        correct_bai = paths["bai_path"].read_bytes()
        # An omitted n_no_coor trailer denotes zero; it cannot erase records
        # whose absence of coordinates was observed independently in the BAM.
        self.assertEqual(correct_bai[-8:], struct.pack("<Q", 0))
        paths["bai_path"].write_bytes(correct_bai[:-8])
        try:
            self.assertEqual(self.validate(snapshot, paths)["no_coordinate"], 0)
        finally:
            paths["bai_path"].write_bytes(correct_bai)

        unplaced_records = record_vectors(r1, r2)
        for row, original in zip(
                unplaced_records[:2], (fastq_records(r1, 1)[0], fastq_records(r2, 2)[0])):
            row.update(flag=77 if original[1] == 1 else 141, ref=-1, pos=-1, mapq=0, cigar=[],
                       next_ref=-1, next_pos=-1, tlen=0, seq=original[2], qual=original[3],
                       tags=[("RG", "Z", RG["ID"])])
        unplaced_paths, _ = self.vectors(unplaced_records)
        unplaced_bai = unplaced_paths["bai_path"].read_bytes()
        self.assertEqual(unplaced_bai[-8:], struct.pack("<Q", 2))
        with_trailer = self.validate(snapshot, unplaced_paths)
        self.assertEqual((with_trailer["primary"], with_trailer["primary_unmapped"],
                          with_trailer["no_coordinate"]), (len(unplaced_records), 2, 2))
        unplaced_paths["bai_path"].write_bytes(unplaced_bai[:-8])
        try:
            with self.assertRaises(self.api._Failure) as missing_nonzero_trailer:
                self.validate(snapshot, unplaced_paths)
            self.assertEqual(missing_nonzero_trailer.exception.code, "index_validation_failed")
        finally:
            unplaced_paths["bai_path"].write_bytes(unplaced_bai)

        wrong = correct_bai[:-8] + struct.pack("<Q", 1)
        paths["bai_path"].write_bytes(wrong)
        self.failure("index_validation_failed", lambda: self.validate(snapshot, paths))
        paths["bai_path"].write_bytes(correct_bai)
        lines = paths["indexed_path"].read_bytes().splitlines(keepends=True)
        first_record = next(i for i, line in enumerate(lines) if not line.startswith(b"@"))
        paths["indexed_path"].write_bytes(b"".join(lines[:first_record] + lines[first_record + 1:]))
        self.failure("index_validation_failed", lambda: self.validate(snapshot, paths))

        def index_sections(raw):
            self.assertEqual(raw[:8], b"BAI\x01" + struct.pack("<I", 1))
            offset, bins = 12, {}
            for _ in range(struct.unpack_from("<I", raw, 8)[0]):
                bid, count = struct.unpack_from("<II", raw, offset)
                bins[bid] = (offset, count)
                offset += 8 + 16 * count
            count = struct.unpack_from("<I", raw, offset)[0]
            linear_start = offset + 4
            linear = list(struct.unpack_from("<" + "Q" * count, raw, linear_start))
            return bins, linear_start, linear


        # A region can begin in an empty window and overlap a later record.
        # Its effective lower bound must not advance past that record.
        gap_starts = [100, 32768]
        gap_r1, gap_r2 = make_pair_at(gap_starts)
        gap_snapshot = self.snapshot(gap_r1, gap_r2)
        gap_paths, _ = self.vectors(record_vectors(gap_r1, gap_r2, gap_starts))
        gap_bai = gap_paths["bai_path"].read_bytes()
        gap_bins, gap_linear_start, gap_linear = index_sections(gap_bai)
        self.assertEqual(len(gap_linear), 3)
        self.assertEqual(gap_linear[1], 0)
        self.assertTrue(0 < gap_linear[0] < gap_linear[2])
        self.assertEqual(self.validate(gap_snapshot, gap_paths)["primary"], 4)
        metadata_offset, metadata_count = gap_bins[37450]
        self.assertEqual(metadata_count, 2)
        last_record_end = struct.unpack_from("<Q", gap_bai, metadata_offset + 16)[0]
        self.assertGreater(last_record_end, gap_linear[2])
        for label, values, valid in (
                ("safe_empty_window", [gap_linear[0], gap_linear[2], gap_linear[2]], True),
                ("unsafe_empty_window", [gap_linear[0], last_record_end, 0], False)):
            with self.subTest(linear_offsets=label):
                changed = bytearray(gap_bai)
                struct.pack_into("<QQQ", changed, gap_linear_start, *values)
                gap_paths["bai_path"].write_bytes(changed)
                try:
                    if valid:
                        self.assertEqual(self.validate(gap_snapshot, gap_paths)["primary"], 4)
                    else:
                        self.failure("index_validation_failed",
                                     lambda: self.validate(gap_snapshot, gap_paths))
                finally:
                    gap_paths["bai_path"].write_bytes(gap_bai)

        # A redundant chunk must not disguise a false genomic-bin assignment.
        one_r1, one_r2 = make_pair_at([600])
        one_snapshot = self.snapshot(one_r1, one_r2)
        one_paths, _ = self.vectors(record_vectors(one_r1, one_r2, [600]))
        one_bai = one_paths["bai_path"].read_bytes()
        bins, _, _ = index_sections(one_bai)
        self.assertEqual(set(bins), {4681, 37450})
        leaf_offset, chunk_count = bins[4681]
        self.assertGreater(chunk_count, 0)
        first_chunk = one_bai[leaf_offset + 8:leaf_offset + 24]
        wrong_assignment = (one_bai[:8]
                            + struct.pack("<I", len(bins) + 1)
                            + struct.pack("<II", 4682, 1) + first_chunk
                            + one_bai[12:])
        with self.subTest(bin_assignment="redundant_wrong_bin"):
            one_paths["bai_path"].write_bytes(wrong_assignment)
            try:
                self.failure("index_validation_failed",
                             lambda: self.validate(one_snapshot, one_paths))
            finally:
                one_paths["bai_path"].write_bytes(one_bai)
        with self.subTest(bin_assignment="allowed_ancestor"):
            promoted = bytearray(one_bai)
            struct.pack_into("<I", promoted, leaf_offset, 585)
            one_paths["bai_path"].write_bytes(promoted)
            try:
                self.assertEqual(self.validate(one_snapshot, one_paths)["primary"], 2)
            finally:
                one_paths["bai_path"].write_bytes(one_bai)

        # A zero interior linear offset is loaded from the next nonzero entry.
        occupied_starts = [600, 17000, 33000]
        occupied_r1, occupied_r2 = make_pair_at(occupied_starts)
        occupied_snapshot = self.snapshot(occupied_r1, occupied_r2)
        occupied_paths, _ = self.vectors(record_vectors(occupied_r1, occupied_r2, occupied_starts))
        occupied_bai = occupied_paths["bai_path"].read_bytes()
        _, linear_start, linear = index_sections(occupied_bai)
        self.assertEqual(len(linear), 3)
        self.assertTrue(0 < linear[0] < linear[1] < linear[2])
        with self.subTest(linear_offsets="occupied_interior_zero"):
            missing = bytearray(occupied_bai)
            struct.pack_into("<Q", missing, linear_start + 8, 0)
            occupied_paths["bai_path"].write_bytes(missing)
            try:
                self.failure("index_validation_failed",
                             lambda: self.validate(occupied_snapshot, occupied_paths))
            finally:
                occupied_paths["bai_path"].write_bytes(occupied_bai)

        # Leading zero and empty interior windows remain admissible.
        sparse_starts = [17000, 49500]
        sparse_r1, sparse_r2 = make_pair_at(sparse_starts)
        sparse_snapshot = self.snapshot(sparse_r1, sparse_r2)
        sparse_paths, _ = self.vectors(record_vectors(sparse_r1, sparse_r2, sparse_starts))
        _, _, sparse_linear = index_sections(sparse_paths["bai_path"].read_bytes())
        self.assertEqual(len(sparse_linear), 4)
        self.assertEqual((sparse_linear[0], sparse_linear[2]), (0, 0))
        self.assertTrue(0 < sparse_linear[1] < sparse_linear[3])
        with self.subTest(linear_offsets="safe_sparse_windows"):
            self.assertEqual(self.validate(sparse_snapshot, sparse_paths)["primary"], 4)

        # A placed unmapped record must not be skipped by a later linear offset.
        # The first pair anchors window zero; the second pair shares a coordinate
        # in window one, with the unmapped first mate before its mapped mate.
        placed_starts = [600, 17000]
        placed_r1, placed_r2 = make_pair_at(placed_starts)
        placed_snapshot = self.snapshot(placed_r1, placed_r2)
        placed_records = record_vectors(placed_r1, placed_r2, placed_starts)
        placed_records[2].update(flag=101, pos=17000, mapq=0, cigar=[],
                                 next_pos=17000, tlen=0)
        placed_records[3].update(flag=153, pos=17000, next_pos=17000, tlen=0)
        placed_paths, _ = self.vectors(placed_records)
        placed_bai = placed_paths["bai_path"].read_bytes()
        placed_bins, placed_linear_start, placed_linear = index_sections(placed_bai)
        placed_leaf_offset, placed_chunks = placed_bins[reg2bin(17000, 17001)]
        self.assertEqual(placed_chunks, 2)
        unmapped_start, unmapped_end, mapped_start, _ = struct.unpack_from(
            "<QQQQ", placed_bai, placed_leaf_offset + 8)
        self.assertLess(unmapped_start, mapped_start)
        self.assertEqual(unmapped_end, mapped_start)
        self.assertEqual(len(placed_linear), 2)
        self.assertLess(placed_linear[0], unmapped_start)
        self.assertEqual(placed_linear[1], unmapped_start)
        with self.subTest(linear_offsets="placed_unmapped_earlier_offset"):
            placed_counts = self.validate(placed_snapshot, placed_paths)
            self.assertEqual((placed_counts["primary_mapped"], placed_counts["primary_unmapped"],
                              placed_counts["no_coordinate"]), (3, 1, 0))
        with self.subTest(linear_offsets="placed_unmapped_skipped_by_mapped_mate"):
            too_late = bytearray(placed_bai)
            struct.pack_into("<Q", too_late, placed_linear_start + 8, mapped_start)
            placed_paths["bai_path"].write_bytes(too_late)
            try:
                self.failure("index_validation_failed",
                             lambda: self.validate(placed_snapshot, placed_paths))
            finally:
                placed_paths["bai_path"].write_bytes(placed_bai)

        # A chunk in an intersecting leaf is insufficient for a record spanning
        # both sides of that leaf: a narrow query on the other side would miss it.
        cross_r1, cross_r2 = make_pair_at([16300])
        crossing = self.snapshot(cross_r1, cross_r2)
        crossing_paths, _ = self.vectors(record_vectors(cross_r1, cross_r2, [16300]))
        self.assertEqual(self.validate(crossing, crossing_paths)["primary"], 2)
        sparse_bai = crossing_paths["bai_path"].read_bytes()
        wrong_leaf = bytearray(sparse_bai)
        self.assertEqual(struct.unpack_from("<I", wrong_leaf, 12)[0], 585)
        struct.pack_into("<I", wrong_leaf, 12, 4681)
        crossing_paths["bai_path"].write_bytes(wrong_leaf)
        try:
            self.failure("index_validation_failed", lambda: self.validate(crossing, crossing_paths))
        finally:
            crossing_paths["bai_path"].write_bytes(sparse_bai)

        # Count access to the actual parsed map at the per-record boundary.
        # The required once-per-index parsing and metadata scan is outside it.
        count = struct.unpack_from("<I", sparse_bai, 8)[0]
        unrelated = b"".join(struct.pack("<II", bid, 0) for bid in range(1000, 1064))
        crowded_bai = sparse_bai[:8] + struct.pack("<I", count + 64) + unrelated + sparse_bai[12:]
        crossing_paths["bai_path"].write_bytes(crowded_bai)
        record_covered = self.api._bai_record_covered

        class CountedBins(Mapping):
            def __init__(self, values):
                self.values_by_bin = values
                self.iterated = []
                self.lookups = []

            def __len__(self):
                return len(self.values_by_bin)

            def __iter__(self):
                for bid in self.values_by_bin:
                    self.iterated.append(bid)
                    yield bid

            def __getitem__(self, bid):
                self.lookups.append(bid)
                return self.values_by_bin[bid]

            def get(self, bid, default=None):
                self.lookups.append(bid)
                return self.values_by_bin.get(bid, default)

        observed_maps = []

        def counted_coverage(bins, item):
            observed = CountedBins(bins)
            observed_maps.append((observed, item))
            return record_covered(observed, item)

        def require_candidate_access(rows):
            self.assertEqual(len(rows), 2)
            for observed, item in rows:
                expected = {reg2bin(item[3], item[3] + item[4])}
                bid = next(iter(expected))
                while bid:
                    bid = (bid - 1) >> 3
                    expected.add(bid)
                self.assertEqual(observed.iterated, [])
                self.assertGreater(len(observed.lookups), 0)
                self.assertLessEqual(len(observed.lookups), 6)
                self.assertLessEqual(set(observed.lookups), expected)

        with patch.object(self.api, "_bai_record_covered", side_effect=counted_coverage):
            self.assertEqual(self.validate(crossing, crossing_paths)["primary"], 2)
        require_candidate_access(observed_maps)

        # A full-map intersection can return the right answer while doing
        # excessive work. This controlled alternative must be detected.
        scanned_maps = []

        def scanned_coverage(bins, item):
            observed = CountedBins(bins)
            scanned_maps.append((observed, item))
            candidates = self.api._containing_bins(item[3], item[3] + item[4])
            matching = set(observed).intersection(candidates)
            return any(begin <= item[0] and item[1] <= end
                       for bid in matching for begin, end in observed.get(bid, ()))

        with patch.object(self.api, "_bai_record_covered", side_effect=scanned_coverage):
            self.assertEqual(self.validate(crossing, crossing_paths)["primary"], 2)
        self.assertTrue(all(len(observed.iterated) >= 64 for observed, _ in scanned_maps))
        with self.assertRaises(AssertionError):
            require_candidate_access(scanned_maps)
        crossing_paths["bai_path"].write_bytes(sparse_bai)

    def test_t16_atomic_schema_refusal_determinism_and_invariance(self):
        # Rollback attempts every owned path even when an ordinary error is
        # followed by cancellations; the first cancellation remains authoritative.
        rollback_original_unlink = Path.unlink
        rollback_names = ("terminal.json", "result.json", "result.pending", "terminal.pending",
                          "result.json.replacement", "terminal.json.replacement")
        for first_cancel, later_cancel in (
                (KeyboardInterrupt("Constructed rollback interruption"),
                 SystemExit("Constructed later rollback exit")),
                (SystemExit("Constructed rollback exit"),
                 KeyboardInterrupt("Constructed later rollback interruption"))):
            with self.subTest(rollback_cancellation=type(first_cancel).__name__):
                cancellation_workspace = self.work / ("rollback-" + type(first_cancel).__name__)
                cancellation_workspace.mkdir()
                for name in rollback_names:
                    (cancellation_workspace / name).write_bytes(b"constructed-owned-rollback")
                cancellation_attempts = []
                ordinary_unlink_error = OSError(5, "Constructed earlier rollback unlink failure")

                def mixed_rollback_unlink(path, *args, **kwargs):
                    if path.parent != cancellation_workspace:
                        return rollback_original_unlink(path, *args, **kwargs)
                    cancellation_attempts.append(path.name)
                    if path.name == "result.json":
                        raise ordinary_unlink_error
                    if path.name == "result.pending":
                        raise first_cancel
                    if path.name == "terminal.pending":
                        raise later_cancel
                    return rollback_original_unlink(path, *args, **kwargs)

                try:
                    with patch.object(Path, "unlink", new=mixed_rollback_unlink), \
                            patch.object(self.api, "_private_json", side_effect=AssertionError(
                                "Rollback failure must not republish a terminal pair")) as no_republish:
                        with self.assertRaises(type(first_cancel)) as rollback_cancelled:
                            self.api._save_terminal(
                                cancellation_workspace, self.api._refusal("deadline_exceeded"),
                                time.monotonic(), replace=True)
                    self.assertIs(rollback_cancelled.exception, first_cancel)
                    self.assertEqual(cancellation_attempts, list(rollback_names))
                    no_republish.assert_not_called()
                    self.assertFalse((cancellation_workspace / "terminal.json").exists())
                    self.assertFalse((cancellation_workspace / "result.json.replacement").exists())
                    self.assertFalse((cancellation_workspace / "terminal.json.replacement").exists())
                    self.assertTrue(all((cancellation_workspace / name).exists()
                                        for name in ("result.json", "result.pending", "terminal.pending")))
                finally:
                    for name in rollback_names:
                        rollback_original_unlink(cancellation_workspace / name, missing_ok=True)

        r1, r2 = fixture_pair()
        snapshot = self.snapshot(r1, r2)
        records = record_vectors(r1, r2)
        paths, _ = self.vectors(records)
        before = {key: digest(path.read_bytes()) for key, path in paths.items()}
        accounting = self.validate(snapshot, paths)
        accepted = constructed_accepted(snapshot, r1, r2, paths, accounting)
        bam, bai = paths["bam_path"].read_bytes(), paths["bai_path"].read_bytes()
        first = self.api._promote(bam, bai, copy.deepcopy(accepted))
        second = self.api._promote(bam, bai, copy.deepcopy(accepted))
        self.assertEqual(first.to_dict(), second.to_dict())
        self.assertEqual(first.artifacts, second.artifacts)
        # The pinned parameter digest is a standalone schema constraint;
        # changing only that field cannot borrow producer-side validation.
        from jsonschema import Draft202012Validator, ValidationError
        standalone_schema = json.loads((ROOT / self.api.SCHEMA_PATH).read_text())
        standalone_validator = Draft202012Validator(standalone_schema)
        standalone_validator.validate(first.to_dict())
        wrong_parameter_digest = first.to_dict()
        parameter_binding = wrong_parameter_digest["canonical_payload"]["accepted_alignment"]
        self.assertNotEqual(parameter_binding["parameter_profile_sha256"], "0" * 64)
        parameter_binding["parameter_profile_sha256"] = "0" * 64
        with self.assertRaises(ValidationError):
            standalone_validator.validate(wrong_parameter_digest)
        self.failure("output_schema_failed",
                     lambda: self.api._validate_export(wrong_parameter_digest))
        self.api._validate_export(first.to_dict())
        # Stored manifests must bind each artifact's own ID to its own digest,
        # even when the standalone structural schema still accepts the values.
        for artifact_key in ("bam_artifact", "bai_artifact"):
            with self.subTest(stored_artifact_digest=artifact_key):
                invalid_export = first.to_dict()
                artifact = invalid_export["canonical_payload"]["accepted_alignment"][artifact_key]
                original_id = artifact["artifact_id"]
                artifact["sha256"] = ("0" if artifact["sha256"] != "0" * 64 else "1") * 64
                self.assertEqual(artifact["artifact_id"], original_id)
                standalone_validator.validate(invalid_export)
                self.failure("output_schema_failed",
                             lambda value=invalid_export: self.api._validate_export(value))

        for field, actual in (("zlib_compile_version", zlib.ZLIB_VERSION),
                              ("zlib_runtime_version", zlib.ZLIB_RUNTIME_VERSION)):
            self.assertEqual(accepted["executor_binding"][field], actual)
            for malformed in (None, "", "x" * 65, "bad version", "1.3\n"):
                with self.subTest(zlib_field=field, malformed=malformed):
                    invalid_export = first.to_dict()
                    binding = invalid_export["canonical_payload"]["accepted_alignment"]["executor_binding"]
                    if malformed is None:
                        del binding[field]
                    else:
                        binding[field] = malformed
                    with self.assertRaises(ValidationError):
                        standalone_validator.validate(invalid_export)
                    self.failure("output_schema_failed",
                                 lambda value=invalid_export: self.api._validate_export(value))
            wrong_runtime = copy.deepcopy(accepted)
            wrong_runtime["executor_binding"][field] = "0" if actual != "0" else "1"
            wrong_runtime["bam_artifact"]["parent_artifact_ids"][5] = (
                "executor-binding:sha256:" + digest(canonical(wrong_runtime["executor_binding"])))
            self.failure("promotion_failed",
                         lambda value=wrong_runtime: self.api._promote(bam, bai, value))
        wrong_parameter_parent = first.to_dict()
        parent_binding = wrong_parameter_parent["canonical_payload"]["accepted_alignment"]
        original_parameter_digest = parent_binding["parameter_profile_sha256"]
        parent_binding["bam_artifact"]["parent_artifact_ids"][3] = "parameters:sha256:" + "0" * 64
        self.assertEqual(parent_binding["parameter_profile_sha256"], original_parameter_digest)
        with self.assertRaises(ValidationError):
            standalone_validator.validate(wrong_parameter_parent)
        self.failure("output_schema_failed",
                     lambda: self.api._validate_export(wrong_parameter_parent))
        wrong_reference_parent = first.to_dict()
        reference_export = wrong_reference_parent["canonical_payload"]["accepted_alignment"]
        reference_parents = reference_export["bam_artifact"]["parent_artifact_ids"]
        self.assertEqual(reference_parents[4],
                         "reference-binding:sha256:" + digest(canonical(reference_export["reference_binding"])))
        reference_parents[4] = "reference-binding:sha256:" + "0" * 64
        reference_path = ["canonical_payload", "accepted_alignment", "bam_artifact", "parent_artifact_ids", 4]
        self.assertTrue(any(error.validator == "const" and list(error.absolute_path) == reference_path
                            for error in standalone_validator.iter_errors(wrong_reference_parent)))
        self.failure("output_schema_failed", lambda: self.api._validate_export(wrong_reference_parent))
        invalid_parent = first.to_dict()
        accepted_export = invalid_parent["canonical_payload"]["accepted_alignment"]
        accepted_export["bai_artifact"]["parent_artifact_ids"] = [accepted_export["bai_artifact"]["artifact_id"]]
        duplicate_kind = first.to_dict()
        duplicate_kind["raw_artifact_refs"][1] = "bam:sha256:" + "0" * 64
        reversed_refs = first.to_dict()
        reversed_refs["raw_artifact_refs"].reverse()
        wrong_roles = first.to_dict()
        wrong_roles["canonical_payload"]["accepted_alignment"]["bam_artifact"]["parent_artifact_ids"] = [
            "bai:sha256:" + format(index, "064x") for index in range(6)]
        reversed_parents = first.to_dict()
        parent_ids = reversed_parents["canonical_payload"]["accepted_alignment"]["bam_artifact"]["parent_artifact_ids"]
        parent_ids[0], parent_ids[1] = parent_ids[1], parent_ids[0]
        for invalid_export in (invalid_parent, duplicate_kind, reversed_refs, wrong_roles, reversed_parents):
            self.failure("output_schema_failed", lambda value=invalid_export: self.api._validate_export(value))
        for parent_index, role in enumerate(("fastq-r1", "fastq-r2", "input-profile",
                                              "parameters", "reference-binding", "executor-binding")):
            with self.subTest(parent_id_suffix="LF", parent_role=role):
                invalid_export = first.to_dict()
                parents = invalid_export["canonical_payload"]["accepted_alignment"]["bam_artifact"][
                    "parent_artifact_ids"]
                parents[parent_index] += "\n"
                self.failure("output_schema_failed",
                             lambda value=invalid_export: self.api._validate_export(value))
        for binding, field in (("executor_binding", "profile_sha256"),
                               ("executor_binding", "runtime_libraries_sha256"),
                               ("reference_binding", "profile_sha256"),
                               ("reference_binding", "contig_dictionary_sha256")):
            with self.subTest(binding=binding, field=field):
                invalid_digest = first.to_dict()
                invalid_digest["canonical_payload"]["accepted_alignment"][binding][field] = "0" * 64
                self.failure("output_schema_failed",
                             lambda value=invalid_digest: self.api._validate_export(value))
        for field, value in (("pairs", 0), ("primary", 0), ("records", 0), ("records", 1)):
            with self.subTest(empty_accounting=field, value=value):
                invalid_export = first.to_dict()
                invalid_export["canonical_payload"]["accepted_alignment"]["accounting"][field] = value
                self.failure("output_schema_failed",
                             lambda value=invalid_export: self.api._validate_export(value))
        self.api._validate_export(self.api._refusal("promotion_failed").to_dict())
        wrong_parent = copy.deepcopy(accepted)
        wrong_parent["bai_artifact"]["parent_artifact_ids"] = ["bam:sha256:" + "0" * 64]
        self.failure("promotion_failed", lambda: self.api._promote(bam, bai, wrong_parent))
        with patch.object(self.api, "_validate_export", side_effect=self.api._Failure("output_schema_failed")):
            self.failure("output_schema_failed", lambda: self.api._promote(bam, bai, copy.deepcopy(accepted)))
        self.assertEqual(first.to_dict(), second.to_dict())
        self.assertEqual(before, {key: digest(path.read_bytes()) for key, path in paths.items()})
        self.api._verify_snapshot(snapshot, time.monotonic() + 10)
        normalized = []
        for ordinal, command in enumerate(("bwa-mem2 mem example-reference-a example-reads",
                                           "bwa-mem2 mem example-reference-b example-reads")):
            source = self.work / ("native-" + str(ordinal) + ".sam")
            destination = self.work / ("normalized-" + str(ordinal) + ".sam")
            original = header(coordinate=False, command=command) + b"".join(sam_record(row) for row in records)
            source.write_bytes(original)
            self.api._normalize_sam_header(source, destination, contigs=CONTIGS, read_group=RG,
                                           deadline=time.monotonic() + 10)
            self.assertEqual(source.read_bytes(), original)
            normalized.append(destination.read_bytes())
            self.assertNotIn(b"\tCL:", destination.read_bytes())
        self.assertEqual(normalized[0], normalized[1])
        self.assertEqual(
            [line for line in normalized[0].splitlines() if not line.startswith(b"@")],
            [sam_record(row).rstrip(b"\n") for row in records],
        )


        shared_deadline_seconds = 3600
        alignment_profile = json.loads(
            (ROOT / "resources/alignment-profiles/paired-fastq-grch38-p14-bwa-mem2-v1.json").read_text())
        self.assertEqual(alignment_profile["resource_budget"]["adapter"]["wall_seconds"],
                         shared_deadline_seconds)
        for timeout, expected in ((shared_deadline_seconds, "input_intake_refused"),
                                  (shared_deadline_seconds + 1, "deadline_exceeded")):
            with self.subTest(shared_timeout_boundary=timeout), \
                    patch.object(self.api, "_capture_input_profile",
                                 side_effect=self.api._Failure("input_intake_refused")) as capture, \
                    patch.object(self.api, "_workspace",
                                 side_effect=AssertionError("Timeout boundary must precede workspace")) as workspace, \
                    patch.object(self.api, "_run_native",
                                 side_effect=AssertionError("Timeout boundary must not execute")) as native:
                refused = self.api.align_paired_fastq(
                    r1, r2, bound_profile(r1, r2), execution_profile=execution_profile(),
                    resources=self.unused_resources(), timeout_seconds=timeout)
            self.assertFalse(refused.is_valid)
            self.assertEqual(refused.artifacts, ())
            self.assertEqual(refused.to_dict()["canonical_payload"]["diagnostics"], [{"code": expected}])
            self.assertEqual(capture.call_count, 1 if timeout == shared_deadline_seconds else 0)
            workspace.assert_not_called()
            native.assert_not_called()

        # Constructed command outputs isolate the promotion boundary. They are
        # unit controls, not execution of the published reference/executor.
        calls, control_workspaces = [], []
        observed_cpu = 7
        native_streams = {key: path.read_bytes() for key, path in paths.items()}
        native_sam_bytes = header(coordinate=False) + b"".join(sam_record(row) for row in records)

        def observed_controls(resources, workspace, deadline, profiles):
            control_workspaces.append(workspace)
            index_prefix = workspace / "unit-unused-index"
            expected_index_files = {}
            for suffix in self.api.INDEX_SUFFIXES:
                data = b"constructed-index-member:" + suffix.encode("ascii")
                member = Path(str(index_prefix) + suffix)
                member.write_bytes(data)
                member.chmod(0o400)
                expected_index_files[suffix] = {"sha256": digest(data), "size_bytes": len(data)}
            index_view = self.api._bind_index_view(index_prefix, workspace, expected_index_files, deadline)
            descriptors = (os.memfd_create("unit-unused-bwa"), os.memfd_create("unit-unused-samtools"))
            observed = self.api._ObservedResources(
                CONTIGS, copy.deepcopy(accepted["reference_binding"]),
                copy.deepcopy(accepted["executor_binding"]), (), index_prefix, descriptors, index_view)
            observed.cpu = observed_cpu
            return observed

        def materialize_controls(profiles, workspace, label, argv, deadline, kind="control",
                                 stdout_path=None, **kwargs):
            self.assertEqual(kwargs.get("cpu"), observed_cpu,
                             "Scientific command lost the observed CPU")
            calls.append(label)
            output = stdout_path or workspace / (label + ".stdout")
            if label == "alignment":
                output.write_bytes(native_sam_bytes)
            elif label == "sort":
                (workspace / "alignment.bam").write_bytes(native_streams["bam_path"])
                output.write_bytes(b"")
            elif label == "index":
                (workspace / "alignment.bam.bai").write_bytes(native_streams["bai_path"])
                output.write_bytes(b"")
            elif label == "decode":
                output.write_bytes(native_streams["decoded_path"])
            elif label == "indexed":
                output.write_bytes(native_streams["indexed_path"])
            else:
                raise AssertionError("Unexpected unit command boundary")
            return output

        # A validation failure discovered after intake cannot replace the
        # explicit primary refusal. No-origin refusal behavior remains in T01.
        primary_failure = self.api._Failure("deadline_exceeded")
        late_validation_armed = [False]
        late_workspaces, explicit_origins = [], []
        original_validate_export = self.api._validate_export
        original_refusal = self.api._refusal

        def late_observation_failure(resources, workspace, deadline, profiles):
            late_workspaces.append(workspace)
            late_validation_armed[0] = True
            raise primary_failure

        def fail_late_validation(value, *, deadline=None):
            if late_validation_armed[0]:
                raise self.api._Failure("output_schema_failed")
            return original_validate_export(value, deadline=deadline)

        def observe_primary_refusal(code, **kwargs):
            explicit_origins.append(kwargs.get("initiating_error"))
            return original_refusal(code, **kwargs)

        with patch.object(self.api, "_observe_resources", side_effect=late_observation_failure), \
                patch.object(self.api, "_validate_export", side_effect=fail_late_validation), \
                patch.object(self.api, "_refusal", side_effect=observe_primary_refusal), \
                patch.object(self.api, "_run_native",
                             side_effect=AssertionError("No native unit execution")):
            late_refused = self.api.align_paired_fastq(
                r1, r2, bound_profile(r1, r2), execution_profile=execution_profile(),
                resources=self.unused_resources())
        self.assertEqual(late_refused.to_dict()["canonical_payload"]["diagnostics"],
                         [{"code": "deadline_exceeded"}])
        self.assertEqual(explicit_origins, [primary_failure])
        self.assertFalse(late_refused.is_valid)
        self.assertEqual(late_refused.artifacts, ())
        self.assertEqual(len(late_workspaces), 1)
        late_saved = json.loads((late_workspaces[0] / "result.json").read_text())
        late_terminal = json.loads((late_workspaces[0] / "terminal.json").read_text())
        self.assertEqual(late_saved, late_refused.to_dict())
        self.assertEqual(late_terminal["status"], "INVALID")
        self.assertEqual(late_terminal["result_sha256"], digest(canonical(late_saved)))
        self.assertIn("_refusal.validation: output_schema_failed", primary_failure.__notes__)
        self.assertLessEqual(len(primary_failure.__notes__), 8)

        # Real owners must all retire before a success seal. Inject failures
        # after closing actual descriptors, and inspect ownership before any
        # fixture fallback can conceal a product cleanup omission.
        real_snapshot_inputs = self.api._snapshot_inputs
        real_snapshot_close = self.api._InputSnapshot.close
        real_observed_close = self.api._ObservedResources.close
        real_save_terminal = self.api._save_terminal
        real_refusal = self.api._refusal
        real_close = self.api.os.close
        for owner_case, fault_role, initial_kind, caller_except in (
                ("success", None, None, False),
                ("preseal_keyboard", None, None, False),
                ("preseal_exit", None, None, False),
                ("preseal_first_cancel", None, None, False),
                ("preseal_cancel_then_ordinary", None, None, False),
                ("preseal_both_ordinary", None, None, False),
                ("snapshot_close", "snapshot", None, False),
                ("executor_close", "executor", None, False),
                ("loader_close", "loader", None, False),
                ("deadline_with_index_close", "index", "failure", False),
                ("command_with_index_interrupt", "index", "failure", False),
                ("bind_with_index_exit", "index", "failure", False),
                ("exit_with_index_interrupt", "index", "system_exit", False),
                ("keyboard_with_snapshot_close", "snapshot", "keyboard", False),
                ("system_exit_with_loader_close", "loader", "system_exit", False),
                ("deadline_during_close", None, None, False),
                ("caller_success", None, None, True),
                ("caller_snapshot_close", "snapshot", None, True),
                ("caller_index_close", "index", None, True),
                ("caller_executor_close", "executor", None, True),
                ("caller_loader_close", "loader", None, True)):
            with self.subTest(real_owner_cleanup=owner_case):
                owned_fds, fd_roles, owner_objects = set(), {}, {}
                close_attempts, owner_attempts, valid_seals, refusal_errors = [], [], [], []
                injected = [False]
                clock = [time.monotonic()]
                cleanup_error = OSError("Constructed real owner close failure")
                if owner_case in ("command_with_index_interrupt", "exit_with_index_interrupt"):
                    cleanup_error = KeyboardInterrupt("index close")
                elif owner_case == "bind_with_index_exit":
                    cleanup_error = SystemExit("index close")
                caller_error = LookupError("Unrelated owner caller exception")
                initiating = (self.api._Failure("deadline_exceeded") if initial_kind == "failure"
                              else KeyboardInterrupt("Constructed owner cancellation")
                              if initial_kind == "keyboard" else SystemExit(29)
                              if initial_kind == "system_exit" else None)
                preseal_errors = {
                    "preseal_keyboard": (cleanup_error, KeyboardInterrupt("Observed owner interrupted")),
                    "preseal_exit": (cleanup_error, SystemExit(37)),
                    "preseal_first_cancel": (KeyboardInterrupt("Snapshot owner interrupted"), SystemExit(41)),
                    "preseal_cancel_then_ordinary": (SystemExit(43), cleanup_error),
                    "preseal_both_ordinary": (cleanup_error, OSError(5, "Later owner failure")),
                }.get(owner_case)
                cancellation = next((error for error in (initiating, cleanup_error, *(preseal_errors or ()))
                                     if isinstance(error, (KeyboardInterrupt, SystemExit))), None)

                def retain_fds(role, descriptors):
                    for fd in descriptors:
                        self.assertNotIn(fd, owned_fds)
                        owned_fds.add(fd)
                        fd_roles[fd] = role

                def own_snapshot(*args, **kwargs):
                    value = real_snapshot_inputs(*args, **kwargs)
                    owner_objects["snapshot"] = value
                    retain_fds("snapshot", value.fds)
                    return value

                def own_observation(resources, workspace, deadline, profiles):
                    value = observed_controls(resources, workspace, deadline, profiles)
                    owner_objects["observed"] = value
                    owner_objects["index"] = value.index_view
                    retain_fds("index", (*value.index_view.fds, value.index_view.parent_fd))
                    retain_fds("executor", value.executable_fds)
                    loader_fd = os.memfd_create("unit-owned-loader")
                    retain_fds("loader", (loader_fd,))
                    # Both executor guards share one actual loader descriptor;
                    # cleanup must close that owner once, without alias retries.
                    value.runtime_guards = {
                        name: self.api._RuntimeGuard(loader_fd, fd, {}, (), "0" * 64)
                        for name, fd in zip(("bwa", "samtools"), value.executable_fds)
                    }
                    return value

                def close_owned_fd(fd):
                    if fd not in owned_fds:
                        return real_close(fd)
                    role = fd_roles[fd]
                    close_attempts.append(fd)
                    real_close(fd)
                    owned_fds.remove(fd)
                    if owner_case == "deadline_during_close" and role == "loader":
                        clock[0] += shared_deadline_seconds + 1
                    if role == fault_role and not injected[0]:
                        injected[0] = True
                        raise cleanup_error

                def close_snapshot(owner):
                    if owner is owner_objects.get("snapshot"):
                        owner_attempts.append("snapshot")
                    result = real_snapshot_close(owner)
                    if preseal_errors is not None and owner is owner_objects.get("snapshot"):
                        raise preseal_errors[0]
                    return result

                def close_observed(owner):
                    if owner is owner_objects.get("observed"):
                        owner_attempts.append("observed")
                    result = real_observed_close(owner)
                    if preseal_errors is not None and owner is owner_objects.get("observed"):
                        raise preseal_errors[1]
                    return result

                def owner_command(*args, **kwargs):
                    if initiating is not None and owner_case != "bind_with_index_exit":
                        raise initiating
                    return materialize_controls(*args, **kwargs)

                def observe_refusal(code, **kwargs):
                    initiating_error = kwargs.get("initiating_error")
                    if initiating_error is not None:
                        refusal_errors.append(initiating_error)
                    return real_refusal(code, **kwargs)

                def observe_seal(workspace, result, started, **kwargs):
                    if result.is_valid:
                        self.assertEqual(owner_attempts, ["snapshot", "observed"])
                        self.assertFalse(owned_fds)
                        self.assertEqual(owner_objects["snapshot"].fds, ())
                        self.assertTrue(owner_objects["index"].closed)
                        self.assertEqual(owner_objects["observed"].executable_fds, ())
                        self.assertIsNone(owner_objects["observed"].runtime_guards)
                        valid_seals.append(workspace)
                    return real_save_terminal(workspace, result, started, **kwargs)

                try:
                    with ExitStack() as stack:
                        stack.enter_context(patch.object(self.api, "_snapshot_inputs", side_effect=own_snapshot))
                        stack.enter_context(patch.object(self.api, "_observe_resources", side_effect=own_observation))
                        stack.enter_context(patch.object(self.api, "_command", side_effect=owner_command))
                        stack.enter_context(patch.object(self.api, "_capacity", return_value=None))
                        stack.enter_context(patch.object(self.api, "_verify_resources", return_value=None))
                        stack.enter_context(patch.object(self.api, "_run_native",
                                                        side_effect=AssertionError("No native unit execution")))
                        stack.enter_context(patch.object(self.api.os, "close", side_effect=close_owned_fd))
                        stack.enter_context(patch.object(self.api._InputSnapshot, "close", new=close_snapshot))
                        stack.enter_context(patch.object(self.api._ObservedResources, "close", new=close_observed))
                        stack.enter_context(patch.object(self.api, "_refusal", side_effect=observe_refusal))
                        stack.enter_context(patch.object(self.api, "_save_terminal", side_effect=observe_seal))
                        stack.enter_context(patch.object(self.api.time, "monotonic", side_effect=lambda: clock[0]))
                        if owner_case == "bind_with_index_exit":
                            stack.enter_context(patch.object(self.api, "_bind_output", side_effect=initiating))
                        if cancellation is not None:
                            with self.assertRaises(type(cancellation)) as raised:
                                self.api.align_paired_fastq(
                                    r1, r2, bound_profile(r1, r2), execution_profile=execution_profile(),
                                    resources=self.unused_resources())
                            self.assertIs(raised.exception, cancellation)
                            if cancellation is cleanup_error:
                                self.assertIs(cancellation.__cause__, initiating)
                        else:
                            if caller_except:
                                try:
                                    raise caller_error
                                except LookupError:
                                    owner_result = self.api.align_paired_fastq(
                                        r1, r2, bound_profile(r1, r2), execution_profile=execution_profile(),
                                        resources=self.unused_resources())
                            else:
                                owner_result = self.api.align_paired_fastq(
                                    r1, r2, bound_profile(r1, r2), execution_profile=execution_profile(),
                                    resources=self.unused_resources())
                    self.assertEqual(getattr(caller_error, "__notes__", []), [])
                    self.assertEqual(owner_attempts, ["snapshot", "observed"])
                    self.assertCountEqual(close_attempts, fd_roles)
                    self.assertEqual(len(close_attempts), len(set(close_attempts)))
                    self.assertFalse(owned_fds)
                    self.assertEqual(owner_objects["snapshot"].fds, ())
                    self.assertTrue(owner_objects["index"].closed)
                    self.assertIsNone(owner_objects["observed"].index_view)
                    self.assertEqual(owner_objects["observed"].executable_fds, ())
                    self.assertIsNone(owner_objects["observed"].runtime_guards)
                    for fd in fd_roles:
                        with self.assertRaises(OSError):
                            os.fstat(fd)
                    self.assertEqual(injected[0], fault_role is not None)
                    if owner_case == "preseal_both_ordinary":
                        self.assertTrue(any(error is preseal_errors[0] for error in refusal_errors))
                        self.assertFalse(any(error is preseal_errors[1] for error in refusal_errors))
                    if initial_kind == "failure" and cancellation is None:
                        self.assertTrue(any(error is initiating for error in refusal_errors))
                    if initiating is not None and cancellation is not cleanup_error:
                        self.assertTrue(getattr(initiating, "__notes__", []))
                        self.assertLessEqual(len(initiating.__notes__), 8)
                    if owner_case in ("success", "caller_success"):
                        self.assertTrue(owner_result.is_valid)
                        self.assertEqual(valid_seals, [control_workspaces[-1]])
                    else:
                        self.assertEqual(valid_seals, [])
                        self.assertFalse((control_workspaces[-1] / "terminal.pending").exists())
                        if cancellation is not None:
                            for name in ("result.json", "terminal.json"):
                                self.assertFalse((control_workspaces[-1] / name).exists())
                        else:
                            self.assertFalse(owner_result.is_valid)
                            expected_code = ("deadline_exceeded" if initial_kind == "failure"
                                             or owner_case == "deadline_during_close" else "malformed_output")
                            self.assertEqual(owner_result.to_dict()["canonical_payload"]["diagnostics"],
                                             [{"code": expected_code}])
                            self.assertEqual(owner_result.artifacts, ())
                finally:
                    for fd in tuple(owned_fds):
                        try:
                            real_close(fd)
                        finally:
                            owned_fds.discard(fd)

        # Isolate the retained replaced-output oracle from the owner-cleanup runs.
        calls.clear()
        affinity = {observed_cpu}

        def observe_before_affinity_change(*args):
            captured = self.api.os.sched_getaffinity(0)
            self.assertEqual(captured, {7})
            observed = observed_controls(*args)
            observed.cpu = min(captured)
            affinity.add(3)
            return observed

        def dispatch_after_affinity_change(*args, **kwargs):
            self.assertEqual(self.api.os.sched_getaffinity(0), {3, 7})
            return materialize_controls(*args, **kwargs)

        def replace_after_validation(observed, deadline):
            promoted_path = observed.index_prefix.parent / "alignment.bam"
            original = promoted_path.read_bytes()
            promoted_path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))

        with ExitStack() as stack:
            stack.enter_context(patch.object(self.api.os, "sched_getaffinity", side_effect=lambda _: set(affinity)))
            stack.enter_context(patch.object(self.api, "_observe_resources", side_effect=observe_before_affinity_change))
            stack.enter_context(patch.object(self.api, "_command", side_effect=dispatch_after_affinity_change))
            stack.enter_context(patch.object(self.api, "_capacity", return_value=None))
            stack.enter_context(patch.object(self.api, "_verify_resources", side_effect=replace_after_validation))
            stack.enter_context(patch.object(self.api, "_run_native",
                                            side_effect=AssertionError("No native unit execution")))
            promotion = stack.enter_context(patch.object(
                self.api, "_promote", side_effect=AssertionError("Replaced output must not be promoted")))
            replaced = self.api.align_paired_fastq(
                r1, r2, bound_profile(r1, r2), execution_profile=execution_profile(),
                resources=self.unused_resources())
        self.assertEqual(calls, ["alignment", "sort", "index", "decode", "indexed"])
        promotion.assert_not_called()
        self.assertFalse(replaced.is_valid)
        self.assertEqual(replaced.artifacts, ())
        self.assertEqual(replaced.to_dict()["canonical_payload"]["diagnostics"],
                         [{"code": "promotion_failed"}])

        # Changing a non-read field must not sever native-to-canonical identity,
        # even when every downstream constructed output agrees with the change.
        real_normalize = self.api._normalize_sam_header
        pristine_streams = native_streams
        altered_records = copy.deepcopy(records)
        altered_records[0]["mapq"] = 59
        altered_paths, _ = self.vectors(altered_records)
        for alteration in ("rewrite", "replace"):
            with self.subTest(normalized_sam_change=alteration):
                first_call = len(calls)
                native_streams = {key: path.read_bytes() for key, path in altered_paths.items()}
                normalized_before = []

                def alter_normalized(source, target, **kwargs):
                    binding = real_normalize(source, target, **kwargs)
                    normalized_before.append(target.read_bytes())
                    if alteration == "replace":
                        target.rename(target.with_suffix(".original"))
                    target.write_bytes(native_streams["sam_path"])
                    target.chmod(0o600)
                    return binding

                try:
                    with ExitStack() as stack:
                        stack.enter_context(patch.object(self.api, "_observe_resources",
                                                         side_effect=observed_controls))
                        stack.enter_context(patch.object(self.api, "_command",
                                                         side_effect=materialize_controls))
                        stack.enter_context(patch.object(self.api, "_capacity", return_value=None))
                        stack.enter_context(patch.object(self.api, "_verify_resources", return_value=None))
                        stack.enter_context(patch.object(self.api, "_normalize_sam_header",
                                                         side_effect=alter_normalized))
                        stack.enter_context(patch.object(self.api, "_run_native",
                                                         side_effect=AssertionError("No native unit execution")))
                        changed = self.api.align_paired_fastq(
                            r1, r2, bound_profile(r1, r2), execution_profile=execution_profile(),
                            resources=self.unused_resources())
                    self.assertEqual(calls[first_call:], ["alignment"])
                    self.assertEqual(normalized_before, [native_sam_bytes])
                    self.assertEqual((control_workspaces[-1] / "native.sam").read_bytes(), native_sam_bytes)
                    self.assertFalse(changed.is_valid)
                    self.assertEqual(changed.artifacts, ())
                    self.assertEqual(changed.to_dict()["canonical_payload"]["diagnostics"],
                                     [{"code": "promotion_failed"}])
                finally:
                    native_streams = pristine_streams

        # Test the seal separately on refusal. A missing BAM or BAI must not
        # conceal an incorrectly committed VALID result.
        original_private_json = self.api._private_json
        original_owned_size = self.api._owned_size
        original_unlink = Path.unlink
        original_rename = self.api.os.rename

        def sealed_success(workspace):
            if not (workspace / "result.json").is_file() or not (workspace / "terminal.json").is_file():
                return None
            raw_result = (workspace / "result.json").read_bytes()
            try:
                stored = json.loads(raw_result)
                terminal = json.loads((workspace / "terminal.json").read_bytes())
                expected = canonical(stored)
            except (ValueError, TypeError, UnicodeError):
                return None
            if raw_result != expected + b"\n":
                return None
            canonical_body = raw_result[:-1]
            if (stored["canonical_status"] == terminal["status"] == "VALID"
                    and terminal["result_sha256"] == digest(canonical_body)):
                return stored, terminal, canonical_body
            return None

        def committed_valid(workspace):
            documents = sealed_success(workspace)
            if documents is None:
                return False
            stored, terminal, canonical_body = documents
            alignment = stored["canonical_payload"]["accepted_alignment"]
            artifacts = ((workspace / "alignment.bam", alignment["bam_artifact"]),
                         (workspace / "alignment.bam.bai", alignment["bai_artifact"]))
            if terminal.get("artifact_ids") != [manifest["artifact_id"] for _, manifest in artifacts]:
                return False
            prepared = []
            for path, manifest in artifacts:
                if not path.is_file():
                    return False
                content = path.read_bytes()
                if not self.api.verify_artifact_bytes(manifest, content).passed:
                    return False
                prepared.append(self.api.PreparedAlignmentArtifact(
                    artifact_id=manifest["artifact_id"], artifact_kind=manifest["artifact_kind"],
                    media_type=manifest["media_type"], content=content, sha256=manifest["sha256"],
                    size_bytes=manifest["size_bytes"],
                    producer_execution_profile_id=manifest["producer_execution_profile_id"],
                    parent_artifact_ids=tuple(manifest["parent_artifact_ids"])))
            try:
                restored = self.api.PairedReadAlignmentResult(canonical_body, tuple(prepared))
            except self.api._Failure:
                return False
            return restored.is_valid

        # Refusal persistence is best effort after an initiating failure.
        # A partial result without a terminal seal is never saved success.
        for initial_code in ("deadline_exceeded", "resource_limit_exceeded"):
            for write_name in ("result.json", "terminal.json"):
                for storage_error in (OSError(30, "Constructed read-only workspace"),
                                      self.api._Failure("resource_limit_exceeded")):
                    with self.subTest(refusal_storage=write_name,
                                      storage_failure=type(storage_error).__name__,
                                      initiating_diagnostic=initial_code):
                        refusal_workspaces, failed_writes = [], []

                        def refuse_before_execution(resources, workspace, deadline, profiles):
                            refusal_workspaces.append(workspace)
                            raise self.api._Failure(initial_code)

                        def fail_refusal_write(path, value, **kwargs):
                            if path.name == write_name:
                                failed_writes.append(path.name)
                                raise storage_error
                            return original_private_json(path, value, **kwargs)

                        with patch.object(self.api, "_observe_resources", side_effect=refuse_before_execution), \
                                patch.object(self.api, "_private_json", side_effect=fail_refusal_write), \
                                patch.object(self.api, "_run_native",
                                             side_effect=AssertionError("No native unit execution")), \
                                patch.object(self.api, "_promote",
                                             side_effect=AssertionError("Refusal must not promote")) as promotion:
                            refused = self.api.align_paired_fastq(
                                r1, r2, bound_profile(r1, r2), execution_profile=execution_profile(),
                                resources=self.unused_resources())
                        self.assertEqual(len(refusal_workspaces), 1)
                        self.assertEqual(failed_writes, [write_name])
                        self.assertFalse(refused.is_valid)
                        self.assertEqual(refused.artifacts, ())
                        self.assertEqual(refused.to_dict(), self.api._refusal(initial_code).to_dict())
                        promotion.assert_not_called()
                        workspace = refusal_workspaces[0]
                        self.assertFalse((workspace / "terminal.json").exists())
                        self.assertIsNone(sealed_success(workspace))
                        self.assertFalse((workspace / "promotion-refusal.json").exists())
                        if write_name == "result.json":
                            self.assertFalse((workspace / "result.json").exists())
                        else:
                            self.assertEqual(json.loads((workspace / "result.json").read_text()), refused.to_dict())

        # New cancellation during refusal storage or its optional log remains
        # observable; it is not an ordinary best-effort storage failure.
        for write_name in ("terminal.json", "promotion-refusal.json"):
            for cancellation in (KeyboardInterrupt("Constructed refusal storage cancellation"),
                                 SystemExit(37)):
                with self.subTest(refusal_storage_cancellation=write_name,
                                  cancellation=type(cancellation).__name__):
                    refusal_workspaces, cancelled_writes = [], []
                    initiating = self.api._Failure("deadline_exceeded")

                    def initiate_before_execution(resources, workspace, deadline, profiles):
                        refusal_workspaces.append(workspace)
                        if write_name == "promotion-refusal.json":
                            (workspace / "result.pending").write_bytes(b"constructed uncommitted output")
                        raise initiating

                    def cancel_refusal_write(path, value, **kwargs):
                        if path.name == write_name:
                            cancelled_writes.append(path.name)
                            raise cancellation
                        return original_private_json(path, value, **kwargs)

                    with patch.object(self.api, "_observe_resources", side_effect=initiate_before_execution), \
                            patch.object(self.api, "_private_json", side_effect=cancel_refusal_write), \
                            patch.object(self.api, "_run_native",
                                         side_effect=AssertionError("No native unit execution")), \
                            patch.object(self.api, "_promote",
                                         side_effect=AssertionError("Refusal must not promote")) as promotion:
                        with self.assertRaises(type(cancellation)) as cancelled:
                            self.api.align_paired_fastq(
                                r1, r2, bound_profile(r1, r2), execution_profile=execution_profile(),
                                resources=self.unused_resources())
                    self.assertIs(cancelled.exception, cancellation)
                    self.assertEqual(cancelled_writes, [write_name])
                    self.assertEqual(len(refusal_workspaces), 1)
                    promotion.assert_not_called()
                    workspace = refusal_workspaces[0]
                    self.assertIsNone(sealed_success(workspace))
                    self.assertFalse((workspace / "result.pending").exists())
                    self.assertFalse((workspace / "terminal.pending").exists())
                    self.assertFalse((workspace / "promotion-refusal.json").exists())
                    if write_name == "terminal.json":
                        self.assertFalse((workspace / "terminal.json").exists())
                    else:
                        stored = json.loads((workspace / "result.json").read_text())
                        terminal = json.loads((workspace / "terminal.json").read_text())
                        self.assertEqual(stored["canonical_status"], "INVALID")
                        self.assertEqual(terminal["status"], "INVALID")
                        self.assertEqual(terminal["result_sha256"], digest(canonical(stored)))
                        self.assertEqual(stored["canonical_payload"]["diagnostics"],
                                         [{"code": "deadline_exceeded"}])

        # Persistence remains mandatory on the success path for both exception classes.
        for write_name in ("result.pending", "terminal.pending"):
            for storage_error in (OSError(30, "Constructed success storage failure"),
                                  self.api._Failure("resource_limit_exceeded")):
                with self.subTest(success_storage=write_name,
                                  storage_failure=type(storage_error).__name__):
                    failed_writes = []

                    def fail_success_write(path, value, **kwargs):
                        if path.name == write_name:
                            failed_writes.append(path.name)
                            raise storage_error
                        return original_private_json(path, value, **kwargs)

                    with ExitStack() as stack:
                        stack.enter_context(patch.object(self.api, "_observe_resources", side_effect=observed_controls))
                        stack.enter_context(patch.object(self.api, "_command", side_effect=materialize_controls))
                        stack.enter_context(patch.object(self.api, "_capacity", return_value=None))
                        stack.enter_context(patch.object(self.api, "_verify_resources", return_value=None))
                        stack.enter_context(patch.object(self.api, "_run_native",
                                                        side_effect=AssertionError("No native unit execution")))
                        stack.enter_context(patch.object(self.api, "_private_json", side_effect=fail_success_write))
                        refused = self.api.align_paired_fastq(
                            r1, r2, bound_profile(r1, r2), execution_profile=execution_profile(),
                            resources=self.unused_resources())
                    self.assertEqual(failed_writes, [write_name])
                    self.assertFalse(refused.is_valid)
                    self.assertEqual(refused.artifacts, ())
                    expected_code = (storage_error.code if isinstance(storage_error, self.api._Failure)
                                     else "malformed_output")
                    self.assertEqual(refused.to_dict(), self.api._refusal(expected_code).to_dict())
                    workspace = control_workspaces[-1]
                    self.assertIsNone(sealed_success(workspace))
                    self.assertEqual(json.loads((workspace / "result.json").read_text()), refused.to_dict())
                    terminal = json.loads((workspace / "terminal.json").read_text())
                    self.assertEqual(terminal["status"], "INVALID")
                    self.assertEqual(terminal["result_sha256"], digest(refused._canonical_json))
                    self.assertEqual(terminal["artifact_ids"], [])
                    self.assertFalse(list(workspace.glob("*.pending")))

        real_verify_bindings, real_open_read, real_rss = (
            self.api._verify_output_bindings, self.api._open_read, self.api._rss)
        for mode in ("success", "joint_artifact_limit", "artifact_overhead_limit",
                     "optional_log_failure", "late_size", "late_deadline",
                     "size_cleanup_denied", "deadline_cleanup_denied", "interrupted_commit",
                     "canonical_refusal_failure"):
            clock = [time.monotonic()]
            initial_time = clock[0]
            finalization_cutoff = initial_time + shared_deadline_seconds
            terminal_admissions, write_admissions = [], []
            success_written = [False]
            failures = {"optional": 0, "cleanup": 0, "commit": 0, "canonical": 0}
            storage_refusal = self.api._Failure("promotion_failed")

            final_artifacts, payload_reads = {}, []

            def observe_final_bindings(bindings, deadline):
                real_verify_bindings(bindings, deadline)
                if any(path.name == "alignment.bam.bai" for path in bindings):
                    for path, binding in bindings.items():
                        if path.name in ("alignment.bam", "alignment.bam.bai"):
                            final_artifacts[path] = binding["size_bytes"]

            def artifact_rss(pid=None):
                if final_artifacts and pid is None:
                    headroom = sum(final_artifacts.values())
                    if mode == "joint_artifact_limit":
                        headroom -= 1
                    elif mode == "success":
                        headroom += 1024 * 1024
                    return self.api.MAX_PARENT_RSS - headroom
                return real_rss(pid)

            def observe_payload_reads(path, maximum, code):
                stream = real_open_read(path, maximum, code)
                if path in final_artifacts:
                    read = stream.read

                    def tracked_read(size):
                        payload_reads.append((path.name, size))
                        return read(size)

                    stream.read = tracked_read
                return stream

            def controlled_private_json(path, value, **kwargs):
                write_admissions.append((path.name, clock[0]))
                self.assertLess(clock[0], finalization_cutoff,
                                "Finalization started diagnostic storage after its cutoff")
                if path.name == "promotion-refusal.json" and mode == "optional_log_failure":
                    failures["optional"] += 1
                    raise OSError("Constructed auxiliary log failure")
                if (path.name == "result.json" and value.get("canonical_status") == "INVALID"
                        and mode == "canonical_refusal_failure"):
                    failures["canonical"] += 1
                    raise OSError("Constructed canonical refusal persistence failure")
                original_private_json(path, value, **kwargs)
                if value.get("status") == "VALID":
                    success_written[0] = True
                    if mode in ("late_deadline", "deadline_cleanup_denied"):
                        clock[0] += shared_deadline_seconds + 1
                    elif mode in ("optional_log_failure", "canonical_refusal_failure"):
                        # Both pending documents exist and the refusal still
                        # has budget to reach the named storage fault.
                        raise storage_refusal

            def controlled_owned_size(workspace, **kwargs):
                size = original_owned_size(workspace, **kwargs)
                if success_written[0] and mode in ("late_size", "size_cleanup_denied"):
                    return self.api.MAX_MUTABLE_BYTES + 1
                return size

            def controlled_unlink(path, *args, **kwargs):
                if (success_written[0] and mode in ("size_cleanup_denied", "deadline_cleanup_denied")
                        and path.name in ("result.json", "terminal.json", "result.pending", "terminal.pending",
                                          "result.json.replacement", "terminal.json.replacement")):
                    failures["cleanup"] += 1
                    raise PermissionError("Constructed cleanup denial")
                return original_unlink(path, *args, **kwargs)

            def controlled_rename(src, dst, *args, **kwargs):
                if mode == "interrupted_commit" and Path(dst).name == "terminal.json":
                    failures["commit"] += 1
                    raise OSError("Constructed terminal seal failure")
                return original_rename(src, dst, *args, **kwargs)

            def controlled_save(workspace, result, started, **kwargs):
                terminal_admissions.append((result.is_valid, clock[0], kwargs.get("deadline")))
                self.assertEqual(kwargs.get("deadline"), finalization_cutoff)
                self.assertLess(clock[0], finalization_cutoff,
                                "Finalization started result or seal persistence after its cutoff")
                return real_save_terminal(workspace, result, started, **kwargs)

            with self.subTest(finalization=mode), ExitStack() as stack:
                stack.enter_context(patch.object(self.api, "_observe_resources", side_effect=observed_controls))
                stack.enter_context(patch.object(self.api, "_command", side_effect=materialize_controls))
                stack.enter_context(patch.object(self.api, "_capacity", return_value=None))
                stack.enter_context(patch.object(self.api, "_verify_resources", return_value=None))
                stack.enter_context(patch.object(self.api, "_run_native",
                                                side_effect=AssertionError("No native unit execution")))
                stack.enter_context(patch.object(self.api.time, "monotonic", side_effect=lambda: clock[0]))
                if mode in ("success", "joint_artifact_limit", "artifact_overhead_limit"):
                    stack.enter_context(patch.object(self.api, "_verify_output_bindings", new=observe_final_bindings))
                    stack.enter_context(patch.object(self.api, "_open_read", new=observe_payload_reads))
                    stack.enter_context(patch.object(self.api, "_rss", new=artifact_rss))
                stack.enter_context(patch.object(self.api, "_private_json", side_effect=controlled_private_json))
                stack.enter_context(patch.object(self.api, "_save_terminal", side_effect=controlled_save))
                stack.enter_context(patch.object(self.api, "_owned_size", side_effect=controlled_owned_size))
                stack.enter_context(patch.object(Path, "unlink", new=controlled_unlink))
                stack.enter_context(patch.object(self.api.os, "rename", side_effect=controlled_rename))
                finalized = self.api.align_paired_fastq(
                    r1, r2, bound_profile(r1, r2), execution_profile=execution_profile(),
                    resources=self.unused_resources())
            workspace = control_workspaces[-1]
            exported = finalized.to_dict()
            self.assertTrue(all(stamp < finalization_cutoff for _, stamp in write_admissions))
            self.assertTrue(all(stamp < deadline for _, stamp, deadline in terminal_admissions))
            if mode == "success":
                self.assertTrue(finalized.is_valid)
                self.assertEqual(payload_reads, [("alignment.bam", len(bam)), ("alignment.bam.bai", len(bai))])
                self.assertTrue(committed_valid(workspace))
                self.assertEqual(finalized.artifacts, first.artifacts)
                self.assertFalse((workspace / "promotion-refusal.json").exists())
                self.assertFalse(list(workspace.glob("*.pending")))
                with tempfile.TemporaryDirectory(dir=self.work) as directory:
                    saved = Path(directory)
                    for name in ("result.json", "terminal.json", "alignment.bam", "alignment.bam.bai"):
                        (saved / name).write_bytes((workspace / name).read_bytes())
                    for name in ("alignment.bam", "alignment.bam.bai"):
                        with self.subTest(saved_artifact=name):
                            path = saved / name
                            original = path.read_bytes()
                            path.unlink()
                            self.assertFalse(committed_valid(saved), "Accepted a missing artifact")
                            path.write_bytes(original[:-1])
                            self.assertFalse(committed_valid(saved), "Accepted a truncated artifact")
                            path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
                            self.assertFalse(committed_valid(saved), "Accepted a changed digest")
                            path.write_bytes(original)
                    self.assertTrue(committed_valid(saved))
                    seal_path = saved / "terminal.json"
                    seal = json.loads(seal_path.read_bytes())
                    seal_path.write_bytes(canonical(dict(seal, artifact_ids=seal["artifact_ids"][::-1])))
                    self.assertFalse(committed_valid(saved), "Accepted reversed artifact IDs")
                    seal_path.write_bytes(canonical(dict(seal, result_sha256="0" * 64)))
                    self.assertFalse(committed_valid(saved), "Accepted the wrong result digest")
                    # Keep the digest seal valid to isolate the manifest size rule.
                    result_path = saved / "result.json"
                    original_result = result_path.read_bytes()
                    saved_result = json.loads(original_result)
                    saved_result["canonical_payload"]["accepted_alignment"]["bam_artifact"]["size_bytes"] += 1
                    encoded = canonical(saved_result)
                    result_path.write_bytes(encoded + b"\n")
                    seal_path.write_bytes(canonical(dict(seal, result_sha256=digest(encoded))))
                    self.assertFalse(committed_valid(saved), "Accepted an incorrect manifest byte count")
                    # Matching bytes and a recomputed seal do not excuse
                    # inconsistent public-result accounting.
                    saved_result = json.loads(original_result)
                    counts = saved_result["canonical_payload"]["accepted_alignment"]["accounting"]
                    self.assertEqual(counts["records"], 256)
                    counts["records"] = 257
                    encoded = canonical(saved_result)
                    result_path.write_bytes(encoded + b"\n")
                    seal_path.write_bytes(canonical(dict(seal, result_sha256=digest(encoded))))
                    self.assertFalse(committed_valid(saved), "Accepted resealed invalid accounting")
                    result_path.write_bytes(original_result)
                    seal_path.write_bytes(canonical(seal))
                    self.assertTrue(committed_valid(saved))
                    original_seal = seal_path.read_bytes()
                    try:
                        result_path.write_bytes(b" " + original_result)
                        self.assertEqual(seal_path.read_bytes(), original_seal)
                        self.assertIsNone(sealed_success(saved))
                        self.assertFalse(committed_valid(saved), "Accepted noncanonical stored result bytes")
                    finally:
                        result_path.write_bytes(original_result)
                    self.assertTrue(committed_valid(saved))
            else:
                self.assertFalse(finalized.is_valid)
                self.assertEqual(finalized.artifacts, ())
                self.assertIsNone(sealed_success(workspace))
            if mode in ("joint_artifact_limit", "artifact_overhead_limit"):
                self.assertEqual(len(final_artifacts), 2)
                self.assertEqual(payload_reads, [], "Read a final payload before checking joint headroom")
                self.assertEqual(exported["canonical_payload"]["diagnostics"], [{"code": "resource_limit_exceeded"}])
            if mode in ("late_deadline", "deadline_cleanup_denied"):
                self.assertGreaterEqual(clock[0], finalization_cutoff)
                self.assertEqual(terminal_admissions, [(True, initial_time, finalization_cutoff)])
                self.assertEqual(failures, {"optional": 0, "cleanup": 0, "commit": 0, "canonical": 0})
                self.assertEqual(exported["canonical_payload"]["diagnostics"], [{"code": "deadline_exceeded"}])
                # Both writes were admitted before expiry, but neither rename
                # was admitted. Their exact pending bytes remain unqualified;
                # exhausted refusal must not start rollback or rewrite them.
                for name in ("result.json", "terminal.json", "promotion-refusal.json"):
                    self.assertFalse((workspace / name).exists())
                self.assertEqual({path.name for path in workspace.glob("*.pending")},
                                 {"result.pending", "terminal.pending"})
                pending_result = json.loads((workspace / "result.pending").read_bytes())
                pending_terminal = json.loads((workspace / "terminal.pending").read_bytes())
                self.assertEqual((pending_result["canonical_status"], pending_terminal["status"]),
                                 ("VALID", "VALID"))
                self.assertEqual(pending_terminal["result_sha256"], digest(canonical(pending_result)))
                self.assertFalse(committed_valid(workspace))
                self.assertFalse(list(workspace.glob("*.replacement")))
            elif mode == "size_cleanup_denied":
                self.assertGreater(failures["cleanup"], 0)
                self.assertEqual(exported["canonical_payload"]["diagnostics"], [{"code": "resource_limit_exceeded"}])
            elif mode == "canonical_refusal_failure":
                self.assertLess(clock[0], finalization_cutoff)
                self.assertEqual(terminal_admissions, [(True, initial_time, finalization_cutoff),
                                                      (False, initial_time, finalization_cutoff)])
                self.assertEqual(failures, {"optional": 0, "cleanup": 0, "commit": 0, "canonical": 1})
                self.assertEqual(exported["canonical_payload"]["diagnostics"], [{"code": storage_refusal.code}])
                self.assertIn("align_paired_fastq.refusal_storage: OSError", storage_refusal.__notes__)
                for name in ("result.json", "terminal.json", "promotion-refusal.json"):
                    self.assertFalse((workspace / name).exists())
                self.assertFalse(list(workspace.glob("*.pending")))
                self.assertFalse(list(workspace.glob("*.replacement")))
            else:
                self.assertEqual(json.loads((workspace / "result.json").read_text()), exported)
                terminal = json.loads((workspace / "terminal.json").read_text())
                self.assertEqual(terminal["status"], exported["canonical_status"])
                self.assertEqual(terminal["result_sha256"], digest(finalized._canonical_json))
                self.assertEqual(terminal["artifact_ids"], [item.artifact_id for item in finalized.artifacts])
                if mode == "optional_log_failure":
                    self.assertLess(clock[0], finalization_cutoff)
                    self.assertEqual(terminal_admissions, [(True, initial_time, finalization_cutoff),
                                                          (False, initial_time, finalization_cutoff)])
                    self.assertEqual(failures, {"optional": 1, "cleanup": 0, "commit": 0, "canonical": 0})
                    self.assertEqual(exported["canonical_status"], "INVALID")
                    self.assertEqual(exported["canonical_payload"]["diagnostics"], [{"code": storage_refusal.code}])
                    self.assertEqual(terminal["status"], "INVALID")
                    self.assertEqual(terminal["artifact_ids"], [])
                    self.assertIn("align_paired_fastq.refusal_log: OSError", storage_refusal.__notes__)
                    self.assertFalse((workspace / "promotion-refusal.json").exists())
                    self.assertFalse(list(workspace.glob("*.pending")))
                elif mode == "late_size":
                    self.assertEqual(exported["canonical_payload"]["diagnostics"], [{"code": "resource_limit_exceeded"}])
                elif mode == "interrupted_commit":
                    self.assertEqual(failures["commit"], 1)
                self.assertFalse(list(workspace.glob("*.replacement")))


        # Exhausted finalization must not begin pending-file rollback. Retain
        # both uncommitted documents without qualifying either as saved success.
        rollback_clock = [time.monotonic()]
        rollback_cutoff = rollback_clock[0] + shared_deadline_seconds
        rollback_attempts, denied_pending = [], []
        rollback_writes = []
        rollback_workspace = None

        def expire_after_pending(path, value, **kwargs):
            rollback_writes.append((path.name, rollback_clock[0]))
            self.assertLess(rollback_clock[0], rollback_cutoff,
                            "Expired finalization attempted diagnostic persistence")
            original_private_json(path, value, **kwargs)
            if value.get("status") == "VALID":
                rollback_clock[0] += shared_deadline_seconds + 1

        def deny_one_pending(path, *args, **kwargs):
            if path.name in ("terminal.json", "result.json", "result.pending", "terminal.pending",
                              "result.json.replacement", "terminal.json.replacement"):
                rollback_attempts.append(path.name)
            if path.name == "result.pending":
                denied_pending.append(path.name)
                raise PermissionError("Constructed one-file pending denial")
            return original_unlink(path, *args, **kwargs)

        try:
            with ExitStack() as stack:
                stack.enter_context(patch.object(self.api, "_observe_resources", side_effect=observed_controls))
                stack.enter_context(patch.object(self.api, "_command", side_effect=materialize_controls))
                stack.enter_context(patch.object(self.api, "_capacity", return_value=None))
                stack.enter_context(patch.object(self.api, "_verify_resources", return_value=None))
                stack.enter_context(patch.object(self.api, "_run_native",
                                                side_effect=AssertionError("No native unit execution")))
                stack.enter_context(patch.object(self.api.time, "monotonic",
                                                side_effect=lambda: rollback_clock[0]))
                stack.enter_context(patch.object(self.api, "_private_json", side_effect=expire_after_pending))
                stack.enter_context(patch.object(Path, "unlink", new=deny_one_pending))
                rollback_result = self.api.align_paired_fastq(
                    r1, r2, bound_profile(r1, r2), execution_profile=execution_profile(),
                    resources=self.unused_resources())
            rollback_workspace = control_workspaces[-1]
            self.assertFalse(rollback_result.is_valid)
            self.assertEqual(rollback_result.artifacts, ())
            self.assertEqual(rollback_result.to_dict()["canonical_payload"]["diagnostics"],
                             [{"code": "deadline_exceeded"}])
            self.assertGreaterEqual(rollback_clock[0], rollback_cutoff)
            self.assertTrue(all(stamp < rollback_cutoff for _, stamp in rollback_writes))
            self.assertEqual(denied_pending, [])
            self.assertEqual(rollback_attempts, [])
            self.assertTrue((rollback_workspace / "result.pending").exists())
            self.assertTrue((rollback_workspace / "terminal.pending").exists())
            self.assertFalse((rollback_workspace / "result.json").exists())
            self.assertFalse((rollback_workspace / "terminal.json").exists())
            self.assertFalse((rollback_workspace / "promotion-refusal.json").exists())
            self.assertFalse(list(rollback_workspace.glob("*.replacement")))
            pending_result = json.loads((rollback_workspace / "result.pending").read_bytes())
            pending_terminal = json.loads((rollback_workspace / "terminal.pending").read_bytes())
            self.assertEqual((pending_result["canonical_status"], pending_terminal["status"]),
                             ("VALID", "VALID"))
            self.assertEqual(pending_terminal["result_sha256"], digest(canonical(pending_result)))
            self.assertIsNone(sealed_success(rollback_workspace))
        finally:
            if rollback_workspace is not None:
                original_unlink(rollback_workspace / "result.pending", missing_ok=True)

        # A failed directory scan cannot qualify either pending file for promotion.
        real_scandir = os.scandir
        for failed_directory in ("root", "subdirectory"):
            with self.subTest(unmeasured_directory=failed_directory):
                workspace = self.work / ("unmeasured-" + failed_directory)
                workspace.mkdir()
                spill = workspace / "spill"
                spill.mkdir()
                (spill / "sort.tmp").write_bytes(b"owned temporary data")
                missing_size = workspace if failed_directory == "root" else spill
                attempted = []

                def unavailable_directory(path):
                    attempted.append(Path(path))
                    if Path(path) == missing_size:
                        raise OSError(errno.EIO, "Constructed directory scan failure")
                    return real_scandir(path)

                with patch.object(os, "scandir", side_effect=unavailable_directory):
                    self.failure("resource_limit_exceeded", lambda: real_save_terminal(
                        workspace, first, time.monotonic(), deadline=time.monotonic() + 30,
                        maximum=self.api.MAX_MUTABLE_BYTES))
                self.assertIn(missing_size, attempted)
                for name in ("result.json", "terminal.json"):
                    self.assertFalse((workspace / name).exists())

        # Canonical replacement cannot start if removal of an existing final
        # seal is denied. The prior pair must remain byte-identical.
        sealed_workspace = self.work / "owned-seal-refusal"
        sealed_workspace.mkdir()
        seal_started = time.monotonic()
        real_save_terminal(sealed_workspace, first, seal_started,
                           deadline=seal_started + 30, maximum=self.api.MAX_MUTABLE_BYTES)
        sealed_before = {name: (sealed_workspace / name).read_bytes()
                         for name in ("result.json", "terminal.json")}
        canonical_result = canonical(json.loads(sealed_before["result.json"]))
        self.assertEqual(sealed_before["result.json"], canonical_result + b"\n")
        self.assertEqual(json.loads(sealed_before["terminal.json"])["result_sha256"], digest(canonical_result))
        seal_unlinks = []

        def deny_existing_seal(path, *args, **kwargs):
            seal_unlinks.append(path.name)
            if path == sealed_workspace / "terminal.json":
                raise PermissionError("Constructed existing seal denial")
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", new=deny_existing_seal), self.assertRaises(PermissionError):
            real_save_terminal(sealed_workspace, self.api._refusal("deadline_exceeded"),
                               seal_started, replace=True)
        self.assertEqual(seal_unlinks, ["terminal.json"])
        self.assertEqual({name: (sealed_workspace / name).read_bytes() for name in sealed_before},
                         sealed_before)

        # Only the final seal rename admitted within the shared allowance may
        # complete after its cutoff. Earlier expiry still produces one refusal.
        original_save_terminal = self.api._save_terminal
        for mode in ("expires_before_terminal_admission", "result_unlink_denied",
                     "workspace_becomes_readonly", "terminal_rename_finishes_late"):
            with self.subTest(terminal_deadline_boundary=mode):
                clock = [time.monotonic()]
                initial_time = clock[0]
                shared_cutoff = initial_time + shared_deadline_seconds
                admitted_at, observed_deadlines = [], []
                denied_result_unlinks, replacement_attempts = [], []
                save_admissions, write_admissions = [], []

                def timing_observation(resources, workspace, deadline, profiles):
                    observed_deadlines.append(("observation", deadline))
                    return observed_controls(resources, workspace, deadline, profiles)

                def timing_command(profiles, workspace, label, argv, deadline, kind="control",
                                   stdout_path=None, **kwargs):
                    observed_deadlines.append((label, deadline))
                    return materialize_controls(
                        profiles, workspace, label, argv, deadline, kind=kind,
                        stdout_path=stdout_path, **kwargs)

                def timing_save(workspace, result, started, *, replace=False,
                                deadline=None, maximum=None):
                    save_admissions.append((result.is_valid, clock[0], deadline))
                    self.assertLess(clock[0], shared_cutoff,
                                    "Expired finalization started refusal persistence")
                    if result.is_valid:
                        observed_deadlines.append(("terminal", deadline))
                    return original_save_terminal(
                        workspace, result, started, replace=replace, deadline=deadline, maximum=maximum)

                def timing_rename(src, dst, *args, **kwargs):
                    if Path(dst).name == "terminal.json":
                        admitted_at.append(clock[0])
                        self.assertLess(clock[0], shared_cutoff)
                        if mode == "terminal_rename_finishes_late":
                            clock[0] = shared_cutoff + 1
                    renamed = original_rename(src, dst, *args, **kwargs)
                    if Path(dst).name == "result.json" and mode != "terminal_rename_finishes_late":
                        clock[0] = shared_cutoff + 1
                    return renamed

                def timing_unlink(path, *args, **kwargs):
                    if clock[0] > shared_cutoff and path.parent == control_workspaces[-1]:
                        if path.name == "result.json" and mode in ("result_unlink_denied", "workspace_becomes_readonly"):
                            denied_result_unlinks.append(json.loads(path.read_bytes())["canonical_status"])
                            raise PermissionError("Constructed unsealed result removal denial")
                        if mode == "workspace_becomes_readonly" and path.exists():
                            raise OSError(30, "Constructed read-only workspace")
                    return original_unlink(path, *args, **kwargs)

                def timing_write(path, value, **kwargs):
                    write_admissions.append((path.name, clock[0]))
                    self.assertLess(clock[0], shared_cutoff,
                                    "Expired finalization started diagnostic storage")
                    if kwargs.get("replace") and path.name == "result.json":
                        replacement_attempts.append(value["canonical_status"])
                    if mode == "workspace_becomes_readonly" and clock[0] > shared_cutoff:
                        raise OSError(30, "Constructed read-only workspace")
                    return original_private_json(path, value, **kwargs)

                with ExitStack() as stack:
                    stack.enter_context(patch.object(self.api, "_observe_resources", side_effect=timing_observation))
                    stack.enter_context(patch.object(self.api, "_command", side_effect=timing_command))
                    stack.enter_context(patch.object(self.api, "_capacity", return_value=None))
                    stack.enter_context(patch.object(self.api, "_verify_resources", return_value=None))
                    stack.enter_context(patch.object(self.api, "_run_native",
                                                    side_effect=AssertionError("No native unit execution")))
                    stack.enter_context(patch.object(self.api.time, "monotonic", side_effect=lambda: clock[0]))
                    stack.enter_context(patch.object(self.api, "_save_terminal", side_effect=timing_save))
                    stack.enter_context(patch.object(self.api.os, "rename", side_effect=timing_rename))
                    stack.enter_context(patch.object(Path, "unlink", new=timing_unlink))
                    stack.enter_context(patch.object(self.api, "_private_json", side_effect=timing_write))
                    finalized = self.api.align_paired_fastq(
                        r1, r2, bound_profile(r1, r2), execution_profile=execution_profile(),
                        resources=self.unused_resources())
                self.assertEqual([label for label, _ in observed_deadlines],
                                 ["observation", "alignment", "sort", "index", "decode", "indexed", "terminal"])
                self.assertTrue(all(deadline == shared_cutoff for _, deadline in observed_deadlines))
                self.assertGreater(clock[0], shared_cutoff)
                self.assertEqual(save_admissions, [(True, initial_time, shared_cutoff)])
                self.assertTrue(all(stamp < shared_cutoff for _, stamp in write_admissions))
                self.assertEqual(denied_result_unlinks, [])
                self.assertEqual(replacement_attempts, [])
                workspace = control_workspaces[-1]
                exported = finalized.to_dict()
                if mode == "terminal_rename_finishes_late":
                    self.assertEqual(admitted_at, [initial_time])
                    self.assertTrue(finalized.is_valid)
                    self.assertTrue(committed_valid(workspace))
                    self.assertEqual(finalized.artifacts, first.artifacts)
                else:
                    self.assertEqual(admitted_at, [])
                    self.assertFalse(finalized.is_valid)
                    self.assertEqual(finalized.artifacts, ())
                    self.assertIsNone(sealed_success(workspace))
                    self.assertEqual(exported["canonical_payload"]["diagnostics"],
                                     [{"code": "deadline_exceeded"}])
                    # The result rename completed before expiry; the final seal
                    # was never admitted. These preserved VALID bytes are not
                    # an accepted result and cannot qualify the failed API call.
                    unsealed = json.loads((workspace / "result.json").read_bytes())
                    pending_terminal = json.loads((workspace / "terminal.pending").read_bytes())
                    self.assertEqual((unsealed["canonical_status"], pending_terminal["status"]),
                                     ("VALID", "VALID"))
                    self.assertEqual(pending_terminal["result_sha256"], digest(canonical(unsealed)))
                    self.assertFalse((workspace / "terminal.json").exists())
                    self.assertFalse((workspace / "result.pending").exists())
                    self.assertFalse((workspace / "promotion-refusal.json").exists())
                    self.assertFalse(list(workspace.glob("*.replacement")))
                    self.assertFalse(committed_valid(workspace))
                    continue
                self.assertEqual(json.loads((workspace / "result.json").read_text()), exported)
                terminal = json.loads((workspace / "terminal.json").read_text())
                self.assertEqual(terminal["status"], exported["canonical_status"])
                self.assertEqual(terminal["result_sha256"], digest(finalized._canonical_json))
                self.assertEqual(terminal["artifact_ids"], [item.artifact_id for item in finalized.artifacts])
                self.assertFalse(list(workspace.glob("*.pending")))


if __name__ == "__main__":
    unittest.main()
