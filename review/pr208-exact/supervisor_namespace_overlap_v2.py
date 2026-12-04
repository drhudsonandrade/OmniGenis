"""Private H17 sampled supervisor 05. Cooperative Linux processes; no publication.

supervise(body, *, entry_ns, deadline_ns, rss_limit, settings) returns JSON
payload, a mutable receipt, and a repeatable root-only final_sample_callback.
body(admit) may call admit.check_alive() at safe post-publication checkpoints.
This nonblocking check is never a grant. It requires a nonblocking cancellation probe.
Failure raises; SupervisionError.receipt retains the first refusal and owned
cleanup outcome. A success return is only a handoff to the caller.
"""
import ctypes
import errno
import fcntl
import hashlib
import json
import mmap
import os
import resource
import select
import signal
import socket
import stat
import time
from contextlib import ExitStack, contextmanager

clock = time.monotonic_ns
DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
PAGESIZE = os.sysconf('SC_PAGE_SIZE')
CANCEL_SIGNALS = frozenset((signal.SIGHUP, signal.SIGINT, signal.SIGQUIT,
                            signal.SIGTERM, signal.SIGALRM))
MAX_PACKET = 49152
MAX_LEADERS = 8192
MAX_MEMBERS = 128
MAX_TIDS = 4096
MAX_MEASUREMENTS = 3
GONE = (FileNotFoundError, ProcessLookupError)
MAX_SAMPLES = 20000
MAX_MEMBER_RECORDS = 100000
_PERIODIC_REMEASUREMENT_CAPABILITY = object()
_VALIDATE_HELPER_CAPABILITY = object()


class SupervisionError(RuntimeError):
    def __init__(self, message, receipt):
        super().__init__(message)
        self.receipt = receipt


def _observation_time():
    # A secondary clock failure cannot replace a refusal or prevent cleanup.
    try: return clock()
    except BaseException: return None


def _stamp_refusal(error):
    if not hasattr(error,'refused_ns'):
        error.refused_ns=_observation_time()
    return error.refused_ns


def require(condition, message):
    if not condition:
        refused=ValueError(message)
        _stamp_refusal(refused)
        raise refused


def _descendants(edges, root):
    require(root in edges, 'root missing in membership')
    children = {}
    for pid, parent in edges.items():
        children.setdefault(parent, []).append(pid)
    stack = [root]
    seen = set()
    while stack:
        pid = stack.pop()
        require(pid not in seen and len(seen) < MAX_MEMBERS, 'membership cycle or cap')
        seen.add(pid)
        stack.extend(children.get(pid, ()))
    return seen


def _rss_sum(values):
    return sum(values)


def _over(value, limit):
    return value > limit


def _checked_probe(before, probe, *args, **kwargs):
    if before is not None: before()
    return probe(*args, **kwargs)


@contextmanager
def _scan_entries(path, before):
    with _checked_probe(before,os.scandir,path) as entries:
        iterator=iter(entries)
        yield iter(lambda:_checked_probe(before,next,iterator,None),None)


class _DiagnosticCutoff(Exception):
    """The optional terminal-group observation has used its local budget."""


def _diagnostic_guard(end):
    def before():
        now = clock()
        if now >= end:
            raise _DiagnosticCutoff()
        return now
    return before


def _read(fd, path, cap, before=None):
    if before is not None: before()
    src = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=fd)
    try:
        if before is not None: before()
        raw = os.read(src, cap + 1)
        require(len(raw) <= cap, 'procfs field cap')
        if before is not None: before()
        require(not os.read(src, 1), 'procfs field cap')
    except BaseException as primary:
        _stamp_refusal(primary)
        try: os.close(src)
        except BaseException as cleanup:
            primary.proc_read_cleanup = 'secondary: '+repr(cleanup)[:512]
        raise
    os.close(src)
    return raw


def _stat(fd, pid, before=None, *, rss=False):
    raw = _read(fd, 'stat', 8192, before)
    number, sep, rest = raw.partition(b' (')
    require(sep and int(number) == pid, 'process identity mismatch')
    end = rest.rfind(b') ')
    require(end >= 0, 'unreadable task comm')
    fields = rest[end+2:].split()
    state = fields[0].decode('ascii')
    ppid, birth = int(fields[1]), int(fields[19])
    require(state in ('R','S','D','Z','T','t','X','x','K','W','P','I') and
            ppid >= 0 and birth >= 0, 'invalid procfs stat')
    pages = int(fields[21]) if rss else None
    require(pages is None or pages >= 0, 'invalid kernel RSS')
    return (ppid, birth, state in ('Z','X','x')), pages


def _visibility():
    __import__("namespace_proc_view").verify_visible_proc()


class LeafTransition(Exception):
    """Only a proven leaf transition can invalidate and rebuild a measurement."""


class ClosingBodyExit(ValueError):
    """Original body became terminal during an authenticated post-done census."""


class UnclassifiedInitialCensusOpen(Exception):
    """Incomplete UNKNOWN observation, never a proved leaf or a phase retry."""


def _require_clean_read(error):
    if hasattr(error,'proc_read_cleanup'):
        raise error


def _record_proc_read_cleanup(receipt, error):
    if hasattr(error, 'proc_read_cleanup'):
        receipt['cleanup'].append(error.proc_read_cleanup)
    if hasattr(error, 'proc_mount_cleanup'):
        receipt['cleanup'].extend(error.proc_mount_cleanup)


def _absent(pid, pin, *, before=None):
    # ENOENT on a fresh path is not an identity witness. The old proc inode
    # must no longer supply stat AND there must not be a replacement by number.
    if before is not None: before()
    try:
        _stat(pin, pid, before=before)
    except GONE as gone:
        _require_clean_read(gone)
        if before is not None: before()
        try:
            os.stat('/proc/'+str(pid), follow_symlinks=False)
        except GONE:
            return type(gone).__name__
        raise ValueError('detected numeric PID reuse: '+str(pid)) from gone
    raise ValueError('pinned member still live or reparented: '+str(pid))


def _note_pin_cleanup_error(account, pid, err):
    errors = account.active_scan.setdefault('pin_cleanup_errors', [])
    if len(errors) < 8:
        errors.append(dict(pid=pid, error=type(err).__name__, errno=getattr(err,'errno',None)))


@contextmanager
def _scan_fd(account, pid, fd, *, retirement=False):
    try:
        yield fd
    except BaseException as primary:
        _stamp_refusal(primary)
        try: os.close(fd)
        except BaseException as cleanup:
            if retirement or account.active_scan is None:
                account.receipt['cleanup'].append('secondary: '+repr(cleanup)[:512])
            else:
                _note_pin_cleanup_error(account,pid,cleanup)
        raise
    else:
        os.close(fd)


class Measurement:
    """Pins and outstanding edges live across all rebuilds of this one scan."""
    def __init__(self, accounting, child, check, stack, *, scheduled_periodic=False):
        self.a, self.child, self.check, self.stack = accounting, child, check, stack
        self.known = dict(accounting.previous)
        self.parents = {info[0] for _,info in self.known.values()}
        self.leaves = self.known.keys() - self.parents
        self.exited = {pid for pid,(_,info) in self.known.items() if info[2]}
        self.owed = {}
        self.departed = set()
        self.scheduled_periodic = scheduled_periodic
        self.unclassified_pid = None

    def remember(self, pid, fd, info):
        if pid not in self.known:
            require(len(self.known) < MAX_MEMBERS*MAX_MEASUREMENTS, 'measurement identity cap')
            pin = _checked_probe(self.check,os.dup,fd)
            self.stack.enter_context(self.scan_fd(pid,pin))
            self.known[pid] = pin, info
        self.parents.add(info[0])
        if info[2]: self.exited.add(pid)

    def scan_fd(self, pid, fd):
        return _scan_fd(self.a,pid,fd)

    def note_read_failure(self, pid, err):
        self.obs.setdefault('first_read_failure',dict(pid=pid,stage=self.obs['stage'],
                            error=type(err).__name__,errno=err.errno,message=str(err)[:256]))
        # A failed directory close prevents treating a vanished member as recoverable.
        if isinstance(err,GONE):
            _require_clean_read(err)
            if self.a.active_scan.get('pin_cleanup_errors'): raise err

    def identity(self, pid, info):
        require(self.unclassified_pid is None or self.unclassified_pid not in (pid, info[0]),
                'unidentified numeric name or parent relationship reappeared')
        if pid in self.known:
            _,old=self.known[pid]
            if pid in self.departed or old[:2]!=info[:2] or (pid in self.exited and not info[2]):
                self.obs['identity_conflict']=dict(pid=pid,previous=old,observed=info)
                raise ValueError('changed pinned identity, parent or exited state: '+str(pid))

    def departure_proof(self, pid, *, before=None):
        require(pid in self.leaves and pid not in (self.a.owner,self.child) and pid not in self.parents,
                'unknown or non-leaf process departure: '+str(pid))
        fd, info = self.known[pid]
        kind = _absent(pid, fd, before=before)
        inode = _checked_probe(before, os.fstat, fd)
        return dict(pid=pid,ppid=info[0],start_ticks=info[1],proc_dev=inode.st_dev,proc_ino=inode.st_ino,
                    pin_stat_error=kind,numeric_path_absent=True)

    def departure(self, pid):
        proof = self.departure_proof(pid,before=self.check)
        self.departed.add(pid)
        return proof

    def changed(self, pid, proof, why):
        self.obs.update(pid=pid, transition=proof)
        raise LeafTransition(why+': '+str(pid))

    def open_info(self, pid):
        # Verify the directory itself before interpreting failures from stat.
        require(pid != self.unclassified_pid, 'unidentified numeric name reappeared')
        self.check()
        try:
            fd = os.open('/proc/'+str(pid), DIR)
        except FileNotFoundError as exc:
            if exc.errno == errno.ENOENT:
                exc.initial_proc_directory_open_pid = pid
            raise
        try:
            if pid in self.known:
                old=_checked_probe(self.check,os.fstat,self.known[pid][0])
                fresh=_checked_probe(self.check,os.fstat,fd)
                if not os.path.samestat(old,fresh):
                    self.obs['identity_conflict']=dict(pid=pid,previous_inode=(old.st_dev,old.st_ino),
                                                       observed_inode=(fresh.st_dev,fresh.st_ino))
                    raise ValueError('detected numeric PID reuse: '+str(pid))
            info, _ = _stat(fd, pid, before=self.check)
            self.check()
            self.identity(pid,info)
            return fd, info
        except BaseException as exc:
            _stamp_refusal(exc)
            try: os.close(fd)
            except BaseException as cleanup:
                _note_pin_cleanup_error(self.a,pid,cleanup)
            raise

    def rooted(self):
        tree = {}
        pending = [(self.a.owner,None)]
        tids = 0
        while pending:
            self.check()
            pid,parent = pending.pop()
            self.obs.update(stage='rooted discovery',pid=pid)
            require(pid not in tree and len(tree)<MAX_MEMBERS, 'ambiguous rooted membership')
            try:
                fd,info = self.open_info(pid)
            except GONE as exc:
                self.note_read_failure(pid,exc)
                self.changed(pid,self.departure(pid),'leaf departed at discovery')
            with self.scan_fd(pid,fd):
                try:
                    require(parent is None or info[0]==parent, 'changed rooted parent edge')
                    self.remember(pid,fd,info)
                    tree[pid]=info
                    with self.scan_fd(pid,_checked_probe(self.check,os.open,'task',DIR,dir_fd=fd)) as tasks:
                        with _scan_entries(tasks,self.check) as it:
                            for ent in it:
                                tids+=1
                                require(tids<=MAX_TIDS and ent.name.isdecimal(), 'thread enumeration cap/identity')
                                with self.scan_fd(pid,_checked_probe(self.check,os.open,ent.name,DIR,dir_fd=tasks)) as tid:
                                    children=_read(tid,'children',65536,self.check).split()
                                require(len(children)+len(pending)<=MAX_MEMBERS,'children enumeration cap')
                                for raw in children:
                                    kid=int(raw)
                                    require(kid>0 and self.owed.get(kid,pid)==pid,'changed discovered parent')
                                    if kid in self.known:
                                        require(kid not in self.departed and self.known[kid][1][0]==pid,
                                                'rooted child reused or reparented')
                                    self.parents.add(pid); self.owed[kid]=pid; pending.append((kid,pid))
                except GONE as exc:
                    self.note_read_failure(pid,exc)
                    self.changed(pid,self.departure(pid),'pinned leaf departed during task walk')
        self.leaves.update(tree.keys()-self.parents)
        return tree

    def flat(self, first):
        # Independent leader/PPID census. Only edges crossing from the known
        # rooted set (and known identities themselves) need persistent fds.
        # Every path from the root to an unlisted descendant has such an edge.
        # A crossing triggers a full rebuild, never admission of a partial set.
        found = {}; seen = set()
        # Enumerate names quickly, then inspect newer PIDs first. In the
        # usual non-wrapped namespace this visits short-lived processes early.
        # Numeric order is an optimization only; no PID is excluded by age.
        with _scan_entries('/proc',self.check) as it:
            for ent in it:
                if ent.name.isdecimal():
                    pid=int(ent.name)
                    require(pid not in seen and len(seen)<MAX_LEADERS,'leader enumeration cap/duplicate')
                    seen.add(pid)
        self.check()
        for pid in sorted(seen,reverse=True):
            self.check(); self.obs.update(stage='independent PPID census',pid=pid)
            require(pid not in self.departed,'possible numeric reuse after observed departure: '+str(pid))
            try:
                fd,info=self.open_info(pid)
            except GONE as exc:
                self.note_read_failure(pid,exc)
                # A narrow prospective periodic invalidation acquires no identity.
                # Existing pins/edges and the already-read flat prefix stay binding.
                protected = ({self.a.owner, self.child} | set(first) | set(self.a.previous)
                             | set(self.known) | set(self.owed) | set(self.owed.values())
                             | self.parents | self.departed | self.exited | set(found)
                             | {info[0] for info in found.values()})
                if (self.scheduled_periodic and self.unclassified_pid is None
                        and getattr(exc, 'initial_proc_directory_open_pid', None) == pid
                        and exc.errno == errno.ENOENT and pid not in protected):
                    require(not (self.owed.keys()-self.known.keys()),
                            'unpinned pending child at unclassified census open')
                    require(found.keys() <= first.keys() and
                            all(info == first[member] for member, info in found.items()),
                            'observed census prefix conflict before unclassified open')
                    self.check()
                    self.obs['unknown_census'] = dict(
                        pid=pid, identity='UNKNOWN', stage='initial_proc_directory_open', initial_directory_open=True, errno=exc.errno,
                        identity_observed=False, observed_ns=clock(), protected_identity_count=len(protected),
                        census_prefix=[dict(pid=member, ppid=info[0], start_ticks=info[1], exited=info[2])
                                       for member, info in sorted(found.items())])
                    missing=UnclassifiedInitialCensusOpen('unclassified initial census open: '+str(pid))
                    missing.pid=pid
                    raise missing from exc
                # All other unreadable identities retain the original refusal.
                proof=self.departure(pid)
                self.obs.setdefault('census_departures',[]).append(proof)
                continue
            with self.scan_fd(pid,fd):
                if pid in first or info[0] in first or pid in self.known:
                    self.remember(pid,fd,info); found[pid]=info
                # A child seen before its parent must also prevent treating
                # that parent as a leaf, irrespective of directory order.
                self.parents.add(info[0])
        return found

    def exit_transition(self, pid, before, after):
        if before==after: return
        if (getattr(self.a,'closing_body_pid',None)==pid==self.child and before[:2]==after[:2]
                and before[0]==self.a.owner and not before[2] and after[2]):
            raise ClosingBodyExit(pid,after[1])
        require(before[:2]==after[:2] and not before[2] and after[2] and pid in self.leaves and
                pid not in self.parents and pid not in (self.a.owner,self.child), 'unstable identity/edge/state')
        self.exited.add(pid)
        return dict(pid=pid,ppid=after[0],start_ticks=after[1],exited=True)

    def read_rows(self, first):
        for pid, expected in sorted(first.items()):
            self.check(); self.obs.update(stage='member RSS',pid=pid)
            fd,_=self.known[pid]
            try: info,pages=_stat(fd,pid,before=self.check,rss=True)
            except GONE as exc:
                self.note_read_failure(pid,exc)
                self.changed(pid,self.departure(pid),'leaf departed before RSS')
            self.check()
            if not info[2] and pages==0:
                require(self.a.cfg.get('readonly_collector_group_recheck') is True
                        and getattr(self.a,'closing_body_pid',None)==pid==self.child
                        and info==expected and info[0]==self.a.owner,'unverified RSS for live member')
                self.identity(pid,info)
                # Do not publish a zero-RSS row. Only a timely terminal pidfd
                # and a successful exit of this pinned body can close the run.
                raise ClosingBodyExit(pid,info[1])
            row=_record(pid,info,pages)
            self.obs['members'].append(row)
            self.obs['partial_rss_bytes']+=row['rss_bytes']
            require(not _over(self.obs['partial_rss_bytes'],self.a.limit),'observed partial RSS exceeds limit')
            require(not info[2] or pages==0,'unexpected RSS on exited process')
            if info[2]:
                try:
                    task_names = _terminal_task_names(self.a,pid,fd,self.check)
                except GONE as exc:
                    self.note_read_failure(pid,exc)
                    task_names = []
                    self.obs['terminal_task_walk_gone'] = type(exc).__name__
                if task_names == []:
                    self.obs['empty_terminal_tasks'] = dict(pid=pid, task_names=task_names, observed_ns=clock())
                    self.identity(pid,info)
                    self.check()
                    proof = self.departure(pid)
                    self.check()
                    self.changed(pid,proof,'pinned leaf departed during terminal task enumeration')
                if task_names!=[str(pid)]:
                    # Preserve the already-read mismatch only. A task name
                    # does not prove liveness. No new proc reads or retry.
                    sample=task_names[:32]
                    # procfs thread names on this Linux path are short
                    # decimal IDs. Bound any unexpected value in the receipt.
                    def evidence_name(name):
                        return name if len(name)<=16 and name.isascii() and name.isdecimal() else '<unexpected>'
                    self.obs['terminal_task_mismatch'] = dict(
                        pid=pid,ppid=info[0],start_ticks=info[1],leader_exited=True,
                        task_count=len(task_names),
                        leader_listed=(str(pid) in sample if len(task_names)<=32 or str(pid) in sample else None),
                        task_names=[evidence_name(name) for name in sample],
                        task_names_truncated=len(task_names)>32)
                    scan = self.a.active_scan
                    if scan['label'] == 'periodic':
                        interval = self.a.cfg['interval_ns']
                        following_tick = self.a.next_tick + interval * (
                            1 + max(0, (scan['start_ns'] - self.a.next_tick)//interval))
                        cutoff = min(self.a.deadline - self.a.cfg['reap_ns'],
                                     scan['start_ns'] + self.a.cfg['max_scan_ns'],
                                     self.a.last_start + self.a.cfg['max_gap_ns'],
                                     following_tick)
                        diagnostics_cutoff=min(cutoff,clock()+5_000_000)
                        self.terminal_worker_recheck(pid, fd, info, diagnostics_cutoff)
                        self.obs['terminal_task_mismatch']['worker_states'] = _diagnose_terminal_workers(
                            fd, pid, info[0], task_names, diagnostics_cutoff)
                        self.check()
                # Proven departure raises LeafTransition and rebuilds; only unproven mismatches reach this check.
                require(task_names==[str(pid)],'exited leader with possible living worker threads')
            self.identity(pid,info)
            transition=self.exit_transition(pid,expected,info)
            if transition: self.changed(pid,transition,'pinned leaf entered exited state')

    def terminal_worker_recheck(self, pid, fd, info, cutoff):
        """One bounded attempt to witness the original pinned-absence proof."""
        prior=self.a.previous.get(pid)
        if (not (self.a.cfg['product_group_recheck'] or self.a.cfg['readonly_collector_group_recheck']) or not self.scheduled_periodic
                or self.a.terminal_group_debit or self.unclassified_pid is not None
                or not self.a.work_active or info[0]!=self.child or not info[2]
                or pid not in self.leaves or pid in self.parents or pid in (self.a.owner,self.child)
                or prior is None or prior[1][:2]!=info[:2] or prior[1][2]
                or self.owed.keys()-self.known.keys()):
            return
        begin=clock()
        close=min(cutoff,begin+5_000_000)
        before = _diagnostic_guard(close)
        try:
            inode = _checked_probe(before, os.fstat, fd)
            prior_inode = _checked_probe(before, os.fstat, prior[0])
        except _DiagnosticCutoff:
            self.check()
            return
        if not os.path.samestat(inode, prior_inode):
            return
        self.a.terminal_group_debit=True
        self.a.receipt["terminal_group_recheck_debits"]=1
        audit=dict(pid=pid,parent=info[0],birth=info[1],proc_dev=inode.st_dev,proc_ino=inode.st_ino,
                   previous_sequence=self.a.receipt['samples'][-1]['sequence'],
                   start_ns=begin,cutoff_ns=close,result='unconfirmed')
        self.obs['terminal_group_recheck']=audit

        self.check()
        try:
            before()
            self.identity(pid,info)
            h=_checked_probe(before,os.pidfd_open,pid,0)  # process-group, not thread
        except _DiagnosticCutoff:
            self.check()
            return
        except GONE:
            audit['pidfd_open_gone']=True
            return
        except OSError as error:
            audit.update(probe_error='pidfd_open',probe_errno=error.errno)
            return
        with self.scan_fd(pid,h):
            try:
                self._observe_terminal_group(pid,fd,info,h,before,audit)
            except _DiagnosticCutoff as expired:
                _require_clean_read(expired)
                self.check()

    def _observe_terminal_group(self, pid, fd, info, handle, before, audit):
        self.check()
        try:
            _pidfd_name(handle,pid,before)
            fresh=_checked_probe(before,os.stat,'/proc/'+str(pid),follow_symlinks=False)
            inode=_checked_probe(before,os.fstat,fd)
            current,_=_stat(fd,pid,before=before)
        except (OSError,ValueError,TypeError,KeyError) as error:
            _require_clean_read(error)
            audit.update(probe_error='post_open_identity',probe_errno=getattr(error,'errno',None))
            return
        if ((inode.st_dev,inode.st_ino)!=(audit['proc_dev'],audit['proc_ino'])
                or not os.path.samestat(inode,fresh) or current!=info):
            audit['probe_error']='unexpected_identity'
            return
        self.identity(pid,current)
        watcher=_checked_probe(before,select.poll)
        _checked_probe(before,watcher.register,handle,select.POLLIN)
        now=before()
        try:
            events=watcher.poll(0)
        except OSError as error:
            audit.update(probe_error='poll',probe_errno=error.errno)
            return
        self.check()
        received=before()
        if len(events)!=1:
            return
        item,mask=events[0]
        if item!=handle or not (mask&select.POLLIN) or mask&~(select.POLLIN|select.POLLHUP):
            return
        audit.update(poll_mask=mask,poll_begin_ns=now,poll_returned_ns=received,group_exit_observed=True)
        # Readiness is not admission. Still require the original proof.
        try:
            before()
            _stat(fd,pid,before=before)
        except GONE as gone:
            _require_clean_read(gone)
            self.check()
            proof=self.departure_proof(pid,before=before)
            self.check()
            observed=before()
            self.departed.add(pid)
            audit.update(result='original_pinned_absence',proof=proof,absence_returned_ns=observed,
                         reason='same_group_ready_and_pinned_stat_gone')
            self.changed(pid,proof,'pinned leaf departed in bounded group-exit recheck')

    def launch_endpoint(self, custody, root_identity, endpoints):
        # Only the synchronous publisher and its as-yet unadmitted child can
        # own a task here. Independently reopen both proc directories at each
        # endpoint; open_info also compares any previously retained inode.
        endpoint = {'members': []}
        endpoints.append(endpoint)
        tree = {}
        for pid, expected_children in ((self.a.owner, [self.child]), (self.child, [])):
            self.check()
            self.obs.update(stage='closed launch identity', pid=pid)
            with ExitStack() as stack:
                fd, info = self.open_info(pid)
                stack.enter_context(self.scan_fd(pid,fd))
                require(not info[2], 'exited closed launch member')
                if pid == self.a.owner:
                    require(info == root_identity, 'entry publisher identity changed')
                else:
                    require(info[0] == self.a.owner, 'child no longer owned by publisher')
                self.remember(pid, fd, info)
                tree[pid] = info
                inode = _checked_probe(self.check,os.fstat,fd)
                actor = dict(pid=pid, ppid=info[0], start_ticks=info[1],
                             proc_dev=inode.st_dev, proc_ino=inode.st_ino, tids=[])
                endpoint['members'].append(actor)
                self.obs['stage'] = 'closed launch task edges'
                tasks = stack.enter_context(self.scan_fd(pid,_checked_probe(self.check,os.open,'task',DIR,dir_fd=fd)))
                with _scan_entries(tasks,self.check) as entries:
                    for ent in entries:
                        require(ent.name.isdecimal(), 'invalid closed launch TID')
                        actor['tids'].append(int(ent.name))
                        require(actor['tids'] == [pid], 'extra or incorrect closed launch TID')
                require(actor['tids'] == [pid], 'closed launch leader TID missing')
                task = stack.enter_context(self.scan_fd(pid,_checked_probe(self.check,os.open,str(pid),DIR,dir_fd=tasks)))
                require(_stat(task,pid,before=self.check)[0] == info, 'closed launch task identity changed')
                raw = _read(task,'children',65536,self.check).split()
                require(len(raw) <= MAX_MEMBERS, 'closed launch children cap')
                actor['children'] = [int(kid) for kid in raw]
                require(actor['children'] == expected_children, 'unexpected closed launch child edge')
        self.obs.update(stage='closed launch child pidfd', pid=self.child)
        endpoint['pidfd'] = custody.launch_witness(self.check)
        return tree

    def closed_launch(self, obs, custody):
        self.obs = obs
        obs.update(stage='closed launch history', pid=self.a.owner)
        pair = {self.a.owner, self.child}
        require(self.child != self.a.owner and custody.a is self.a and custody.pid == self.child,
                'closed launch custody mismatch')
        require(not self.known or self.known.keys() == pair, 'unexpected prior pinned membership')
        samples = self.a.receipt['samples']
        baseline, = samples[0]['members']
        require(baseline['pid'] == self.a.owner and not baseline['exited'], 'missing live entry publisher')
        root_identity = baseline['ppid'], baseline['start_ticks'], False
        # A slow first hello may follow a full periodic scan. No other actor,
        # disappearance, or rebuilt view may be forgotten at this boundary.
        for prior in samples[1:]:
            self.check()
            require(prior['complete'] and not prior.get('incomplete_measurements') and
                    not prior.get('prior_departures') and len(prior['members']) == 2 and
                    {m['pid'] for m in prior['members'] if not m['exited']} == pair,
                    'unexpected prior launch membership history')
        proof = dict(sequence=1, endpoints=[])
        obs['launch_barrier'] = proof
        first = self.launch_endpoint(custody, root_identity, proof['endpoints'])
        self.read_rows(first)
        last = self.launch_endpoint(custody, root_identity, proof['endpoints'])
        require(first == last and proof['endpoints'][0] == proof['endpoints'][1],
                'closed launch endpoints disagree')
        return first

    def run(self, obs, closing):
        self.obs=obs
        first=self.rooted()
        require(self.child in first and first[self.child][0]==self.a.owner and
                all(pid==self.child or i[0]!=self.a.owner for pid,i in first.items()),
                'unexpected direct-child membership')
        if closing: require(len(first)==2,'handoff membership includes other processes')
        for pid in self.known.keys()-first.keys():
            obs.update(stage='previous membership',pid=pid)
            obs.setdefault('prior_departures',[]).append(self.departure(pid))
        # New at the second endpoint is provably born later only if the Linux
        # start tick is strictly beyond the enclosing CLOCK_BOOTTIME tick.
        boot_ns=_checked_probe(self.check,time.clock_gettime_ns,time.CLOCK_BOOTTIME)
        boot_tick=boot_ns*_checked_probe(self.check,os.sysconf,'SC_CLK_TCK')//1_000_000_000
        self.read_rows(first)
        if self.a.progress is not None:
            headroom=self.a.receipt['headroom_attempt']
            # Give the restricted child a bounded chance to be scheduled
            # between the existing checks. No progress means original refusal.
            window_units = _units(self.a.progress)
            overlap = headroom['overlap_wait'] = __import__('busy_overlap_trial').wait_for_overlap(
                lambda:_units(self.a.progress),window_units,self.check,
                now=clock,pause=time.sleep,cutoff=self.a.cfg['tick']+self.a.cfg['interval_ns'])
            require(overlap['observed_units']-window_units>=2,'insufficient progress between membership observations')
        second=self.flat(first)
        # Validate every observation already collected before acting on a
        # recoverable change. A transition cannot mask a second ambiguity.
        removed=first.keys()-second.keys(); added=second.keys()-first.keys()
        changes=[]
        if removed or added:
            obs['endpoint_delta']=dict(removed=sorted(removed),added=sorted(added))
            require(len(removed)+len(added)==1,'unresolved concurrent membership changes')
        for pid in removed:
            obs['pid']=pid
            changes.append((pid,self.departure(pid),'leaf departed between endpoints'))
        for pid in added:
            info=second[pid]; obs['pid']=pid
            require(not closing and pid not in self.departed and info[0] in first and info[0]!=self.a.owner and
                    pid not in self.parents and info[1]>boot_tick and not info[2], 'unproven new leaf membership')
            self.leaves.add(pid)
            proof=dict(pid=pid,ppid=info[0],start_ticks=info[1],first_end_boot_tick=boot_tick)
            changes.append((pid,proof,'new pinned leaf after first endpoint'))
        for pid in first.keys() & second.keys():
            obs.update(stage='pinned endpoint',pid=pid)
            try: end,_=_stat(self.known[pid][0],pid,before=self.check)
            except GONE as exc:
                self.note_read_failure(pid,exc)
                changes.append((pid,self.departure(pid),'leaf departed during endpoint verification'))
                continue
            self.identity(pid,end)
            require(not second[pid][2] or end[2],'exited endpoint identity became live')
            transition=self.exit_transition(pid,first[pid],end)
            if transition: changes.append((pid,transition,'pinned leaf entered exited state'))
        if changes:
            obs['endpoint_transitions']=[proof for _,proof,_ in changes]
            require(len(changes)==1,'unresolved concurrent endpoint transitions')
            self.changed(*changes[0])
        # Pins kept from previous scans/rebuilds must remain gone or still be
        # members. A replacement outside the tree is also a veto.
        for pid in self.departed:
            obs.update(stage='departed pin recheck',pid=pid)
            self.departure(pid)
        require(self.owed.keys() <= (first.keys() | self.departed), 'unresolved observed child edge')
        if self.unclassified_pid is not None:
            # Absence of a numeric name is not a recovered identity or lineage.
            # Any presence/error now refuses; no newly read identity is substituted.
            self.obs.update(stage='unclassified numeric-name closing check',pid=self.unclassified_pid)
            self.check()
            try:
                fd=os.open('/proc/'+str(self.unclassified_pid),DIR)
            except FileNotFoundError as exc:
                require(exc.errno==errno.ENOENT,'unresolved numeric-name absence error')
                self.obs['unclassified_numeric_name_absent']=dict(pid=self.unclassified_pid,
                        identity='UNKNOWN',numeric_name_absent=True,observed_ns=clock())
            else:
                os.close(fd)
                raise ValueError('unidentified numeric name present at replacement endpoint')
            self.check()
        return first


def _close_tree(tree, *, on_error=None):
    first_error=None
    for pid in tuple(tree):
        fd,_=tree.pop(pid)
        try:
            os.close(fd)
        except BaseException as error:
            if first_error is None:
                first_error=error
                _stamp_refusal(error)
            if on_error is not None:
                on_error(pid,error)
    if first_error is not None:
        raise first_error


def _record(pid, identity, pages):
    parent, birth, dead = identity
    return dict(pid=pid, ppid=parent, start_ticks=birth, exited=dead, rss_bytes=pages*PAGESIZE)


class Accounting:
    def __init__(self, entry, deadline, limit, cfg):
        self.owner = os.getpid()
        self.entry, self.deadline, self.limit, self.cfg = entry, deadline, limit, cfg
        self.previous = {}
        self.last_start = self.last_end = entry
        self.next_tick = entry + cfg['interval_ns']
        self.nmembers = 0
        self.first_failure = self.active_scan = None
        self.terminal_group_debit = False
        self.progress = None
        self.work_active = False
        self.final_guard = None
        self.receipt = dict(schema='h17.private.sampled-rss.v2', entry_ns=entry,
                            deadline_ns=deadline, rss_limit_bytes=limit,
                            rss_source='Linux proc pid stat field 24 * SC_PAGE_SIZE',
                            page_bytes=PAGESIZE, samples=[], sampled_peak_bytes=0,
                            max_scan_ns=0, max_gap_ns=0, missed_ticks=0, preliminary_restarts=0, periodic_remeasurements=0, helper_remeasurements=0,
                            failure=None, body_wait4=None, cleanup=[])

    def check(self):
        require(os.getpid()==self.owner, 'decision parent identity lost')
        if self.first_failure is not None:
            raise SupervisionError(self.first_failure, self.receipt)
        cancel = self.cfg['cancelled']()
        require(cancel is None, 'parent cancellation: '+str(cancel))
        now = clock()
        require(now < self.deadline, 'phase deadline expired')
        if self.work_active:
            require(now < self.deadline-self.cfg['reap_ns'], 'phase deadline cleanup reserve reached')
        require(now-self.last_start <= self.cfg['max_gap_ns'], 'sample gap exceeded')
        return now

    def latch(self, exc):
        if self.first_failure is None:
            now=_stamp_refusal(exc)
            self.first_failure = f'{type(exc).__name__}: {str(exc)[:1024]}'
            _record_proc_read_cleanup(self.receipt, exc)
            self.receipt.update(automatic_retry=False,attempt_reusable=False,publication_allowed=False,
                                failure_ns=now, failure_errno=getattr(exc, 'errno', None),
                                since_last_complete_end_ns=None if now is None else now-self.last_end,
                                incomplete_scan=self.active_scan)
        if 'custody_confirmation' in self.receipt:
            self.receipt['custody_confirmation']['no_debt']=False
            self.receipt.update(quarantine=True)
            self.receipt.setdefault('retirement', dict(status='RETIREMENT_UNCONFIRMED',quarantine=True,
                    body_waited=True,observation_ns=_observation_time(),error='publisher handoff or tail refused'))
        self.receipt['failure']=self.first_failure
        return SupervisionError(self.first_failure, self.receipt)

    def solo(self,before):
        # Only this single thread can create/reap a direct child here. Check
        # both sides of the RSS read; an existing child (even zombie) vetoes.
        pid=self.owner
        with ExitStack() as stack:
            fd=stack.enter_context(_scan_fd(self,pid,_checked_probe(before,os.open,'/proc/'+str(pid),DIR)))
            tasks=stack.enter_context(_scan_fd(self,pid,_checked_probe(before,os.open,'task',DIR,dir_fd=fd)))
            task=stack.enter_context(_scan_fd(self,pid,_checked_probe(before,os.open,str(pid),DIR,dir_fd=tasks)))
            def empty():
                require(_checked_probe(before,os.listdir,tasks)==[str(pid)] and not _read(task,'children',65536,before).strip(),
                        'root-only membership or single-thread assumption failed')
            obs=dict(stage='solo',pid=pid,members=[],partial_rss_bytes=0,complete=False)
            self.active_scan['attempts'].append(obs)
            empty(); identity,pages=_stat(fd,pid,before=before,rss=True)
            require(not identity[2] and pages>0,'unverified RSS for live controller')
            row=_record(pid,identity,pages)
            obs.update(members=[row],partial_rss_bytes=row['rss_bytes'])
            empty(); require(not identity[2], 'non-live controller')
            return obs['members']

    def combined(self, child, time_check, closing, launch=None, *, scheduled_periodic=False, validate_helper=False,
                 pending_pins=None):
        with ExitStack() as stack:
            require(not (scheduled_periodic and validate_helper), "Mixed scan authority")
            scan=Measurement(self,child,time_check,stack,scheduled_periodic=scheduled_periodic or validate_helper)
            assisted_replacement=False
            for attempt in range(MAX_MEASUREMENTS):
                obs=dict(start_ns=clock(),members=[],partial_rss_bytes=0,complete=False)
                self.active_scan['attempts'].append(obs)
                try:
                    time_check()
                    if launch is None:
                        first=scan.run(obs,closing)
                    else:
                        first=scan.closed_launch(obs,launch)
                except BaseException as exc:
                    _stamp_refusal(exc)
                    obs.update(end_ns=_observation_time(),error=type(exc).__name__+': '+str(exc)[:1024])
                    if isinstance(exc,OSError) and 'pid' in obs: scan.note_read_failure(obs['pid'],exc)
                    if exc.refused_ns is None or obs['end_ns'] is None or assisted_replacement or self.active_scan.get('pin_cleanup_errors'):
                        raise
                    special=obs.get('terminal_group_recheck',{})
                    if special.get('result')=='original_pinned_absence':
                        require(type(exc) is LeafTransition and scheduled_periodic and not validate_helper
                                and not closing and launch is None and scan.unclassified_pid is None,
                                'invalid group-exit full rebuild')
                        assisted_replacement=True
                    if isinstance(exc,UnclassifiedInitialCensusOpen):
                        require(launch is None and (scheduled_periodic or validate_helper) and not closing
                                and scan.unclassified_pid is None,'unclassified census replacement not eligible')
                        if validate_helper:
                            require(self.cfg['validate_helper_remeasurement'] is True
                                    and self.receipt['helper_remeasurements']==0
                                    and {row['pid'] for row in obs['members']}=={self.owner,child}
                                    and set(scan.owed)<= {child},
                                    'helper replacement requires original pair and no outstanding edge')
                        require(not (scan.owed.keys()-scan.known.keys()),'unpinned pending child at replacement')
                        require(attempt+1<MAX_MEASUREMENTS,'no original measurement slot for replacement')
                        self.nmembers+=len(obs['members'])
                        require(self.nmembers<=MAX_MEMBER_RECORDS,'partial evidence capacity exhausted')
                        scan.unclassified_pid=exc.pid
                        self.receipt['preliminary_restarts']+=1
                        self.receipt['helper_remeasurements' if validate_helper else 'periodic_remeasurements']+=1
                        continue
                    # Following UNKNOWN, the one immediately fresh pass must finish.
                    # It cannot invoke the ordinary leaf-rebuild path for a third pass.
                    if scan.unclassified_pid is not None: raise
                    if launch is not None or not isinstance(exc,LeafTransition): raise
                    require(not (scan.owed.keys()-scan.known.keys()),'unpinned pending child at transition')
                    require(attempt+1<MAX_MEASUREMENTS,'unresolved membership after bounded rebuilds')
                    self.nmembers+=len(obs['members'])
                    require(self.nmembers<=MAX_MEMBER_RECORDS,'partial evidence capacity exhausted')
                    self.receipt['preliminary_restarts']+=1
                    continue
                if validate_helper and scan.unclassified_pid is not None:
                    require(set(first)=={self.owner,child} and set(scan.owed)<= {child},
                            'helper replacement could not reprove original pair')
                current={} if pending_pins is None else pending_pins
                try:
                    for pid,info in first.items():
                        time_check()
                        current[pid]=os.dup(scan.known[pid][0]),info
                    time_check()
                    if pending_pins is None: self.close_previous()
                except BaseException as original:
                    _stamp_refusal(original)
                    try:
                        _close_tree(current,on_error=lambda pid,err: _note_pin_cleanup_error(self,pid,err))
                    except BaseException as cleanup:
                        raise original from cleanup
                    raise
                if pending_pins is None: self.previous=current
                if assisted_replacement and self.cfg.get('readonly_collector_group_recheck') is True:
                    obs['terminal_replacement_end_ns']=clock()
                return obs['members']

    def close_previous(self, checks_pending=True, *, pins=None):
        def record_error(pid,error):
            if checks_pending:
                self.receipt['prior_pin_check_unavailable'] = True
            self.receipt.setdefault('prior_pin_close_errors',[]).append(
                dict(pid=pid,error=type(error).__name__,errno=getattr(error,'errno',None)))
        _close_tree(self.previous if pins is None else pins,on_error=record_error)

    def check_previous(self, current, *, before=None):
        require(not self.receipt.get('prior_pin_check_unavailable'), 'prior pin identity checks unavailable')
        for pid,(old_fd,old) in self.previous.items():
            if before is not None: before()
            try:
                info,_=_stat(old_fd,pid,before=before)
            except GONE as gone:
                _require_clean_read(gone)
                _absent(pid,old_fd,before=before)
                require(pid not in current, 'detected sampled PID reuse')
                continue
            if pid!=self.owner:
                require(pid in current and info[:2]==old[:2]==current[pid][1][:2],
                        'previous member survived outside its sampled lineage')

    def sample(self, label, child=None, closing=False, *, launch=None, _periodic_capability=None,
               _helper_capability=None, _helper_sequence=None):
        pending={}
        try:
            sample=Accounting._measure_sample(self,label,child,closing,launch,_periodic_capability,
                                              _helper_capability,_helper_sequence,pending)
        except BaseException as primary:
            if pending:
                _stamp_refusal(primary)
                try: _close_tree(pending,on_error=lambda pid,err:_note_pin_cleanup_error(self,pid,err))
                except BaseException as cleanup: raise primary from cleanup
            raise
        # The completed receipt and its pins now describe the same census.
        # Releasing superseded descriptors can take time or fail independently.
        superseded,self.previous=self.previous,pending
        if superseded: self.close_previous(pins=superseded)
        return sample

    def _measure_sample(self,label,child,closing,launch,_periodic_capability,_helper_capability,_helper_sequence,
                        pending_pins):
        require(_periodic_capability is None or _periodic_capability is _PERIODIC_REMEASUREMENT_CAPABILITY,
                'unknown scheduled-periodic capability')
        scheduled_periodic=_periodic_capability is _PERIODIC_REMEASUREMENT_CAPABILITY
        require(not scheduled_periodic or (label=='periodic' and child is not None and not closing and launch is None),
                'scheduled-periodic capability used outside its sampling path')
        helper = _helper_capability is _VALIDATE_HELPER_CAPABILITY
        require((_helper_capability is None and _helper_sequence is None) or
                (helper and self.cfg.get('validate_helper_remeasurement') is True and label=='helper'
                 and child is not None and not closing and launch is None and not scheduled_periodic
                 and type(_helper_sequence) is int and _helper_sequence>=2),
                'helper capability used outside authenticated VALIDATE dispatch')
        helper_eligible = helper and self.receipt['helper_remeasurements']==0
        start = self.check()
        self.active_scan = dict(label=label,start_ns=start,complete=False,attempts=[])
        progress = self.progress if label == 'busy-admission' and self.progress is not None else None
        if progress is not None:
            transfer=self.cfg['tick']+self.cfg['interval_ns']
            require(start<transfer,'busy census reached transfer cutoff')
            h = self.receipt['headroom_attempt']
            h.update(scan_start_ns=start, first_read_ns=clock(), first_units=_units(progress),
                     first_chunk_ns=ctypes.c_uint64.from_buffer(progress,8).value)
            require(h['first_units']>0 and h['bootstrap_begin_ns']<=h['first_chunk_ns']<h['tick_ns'],
                    'body not busy before scheduled tick')
        scan_cpu = time.process_time_ns()
        def bounded():
            now=self.check()
            require(now-start <= self.cfg['max_scan_ns'], 'scan duration exceeded')
            return now
        def before_busy_probe():
            now=bounded()
            require(now<transfer,'busy census reached transfer cutoff')
            return now
        before=bounded if progress is None else before_busy_probe
        if child is None:
            rows=self.solo(before)
            self.check_previous({self.owner:(None,None)},before=before)
        else:
            try:
                rows=self.combined(child,before,closing,launch,scheduled_periodic=scheduled_periodic,
                                   validate_helper=helper_eligible,pending_pins=pending_pins)
            except ClosingBodyExit as observed:
                # The monitor may accept this terminal observation only after clean release.
                if self.active_scan.get('pin_cleanup_errors'):
                    raise self.latch(observed) from observed
                raise
        bounded()
        if progress is not None:
            h.update(last_units=_units(progress), last_read_ns=clock())
        cpu_ns=time.process_time_ns()-scan_cpu
        end=clock()
        if progress is not None:
            h['scan_end_ns']=end
            require(end<=transfer,'busy census reached transfer cutoff')
        gap=end-self.last_start
        duration=end-start
        require(end<self.deadline and gap<=self.cfg['max_gap_ns'] and duration<=self.cfg['max_scan_ns'],
                'deadline, scan or sample gap exceeded')
        if self.work_active:
            require(end < self.deadline-self.cfg['reap_ns'], 'phase deadline cleanup reserve reached')
        total=_rss_sum(row['rss_bytes'] for row in rows)
        r=self.receipt
        require(len(r['samples'])<MAX_SAMPLES and self.nmembers+len(rows)<=MAX_MEMBER_RECORDS,
                'sample evidence capacity exhausted')
        sample=dict(sequence=len(r['samples'])+1,label=label,start_ns=start,end_ns=end,
                    member_count=len(rows),members=rows,rss_bytes=total,complete=True,scan_cpu_ns=cpu_ns,scan_wall_ns=duration)
        attempts=self.active_scan['attempts']
        if launch is not None: sample['launch_barrier'] = attempts[-1]['launch_barrier']
        if attempts[:-1]: sample['incomplete_measurements']=attempts[:-1]
        if attempts and 'unclassified_numeric_name_absent' in attempts[-1]:
            absent=attempts[-1]['unclassified_numeric_name_absent']
            require((scheduled_periodic or helper_eligible) and len(attempts)>=2 and 'unknown_census' in attempts[-2],
                    'replacement evidence lacks its immediate UNKNOWN predecessor')
            proof=dict(eligibility='supervisor_validate_helper' if helper_eligible else 'supervisor_scheduled_periodic',
                       unknown_pid=absent['pid'],identity='UNKNOWN',original_scan_start_ns=start,
                       replacement_start_ns=attempts[-1]['start_ns'],numeric_name_absence=absent)
            if helper_eligible:
                proof.update(request_sequence=_helper_sequence, owner_pid=self.owner,body_pid=child)
                sample['helper_remeasurement']=proof
            else:
                sample['periodic_remeasurement']=proof
        if attempts and attempts[-1].get('prior_departures'):
            sample['prior_departures']=attempts[-1]['prior_departures']
        if attempts and 'terminal_replacement_end_ns' in attempts[-1]:
            fresh=attempts[-1]
            start2,end2=fresh['start_ns'],fresh['terminal_replacement_end_ns']
            require(len(attempts)>=2 and attempts[-2]['end_ns']<=start2<end2<=end
                    and sample.get('prior_departures'),'incomplete group-exit replacement window')
            membership=json.dumps([rows,sample['prior_departures']],sort_keys=True,
                                  separators=(',',':'),allow_nan=False).encode()
            sample['terminal_group_replacement']=dict(start_ns=start2,end_ns=end2,
                                                     membership_sha256=hashlib.sha256(membership).hexdigest())
        require(not _over(total,self.limit), 'sampled RSS exceeds limit')
        bounded()
        r['samples'].append(sample)
        self.active_scan=None
        if child is not None:
            r.setdefault('spawn_to_first_combined_ns',end-r['fork_begin_ns'])
        self.nmembers+=len(rows)
        r['sampled_peak_bytes']=max(r['sampled_peak_bytes'],total)
        r['max_scan_ns']=max(r['max_scan_ns'],duration)
        r['max_gap_ns']=max(r['max_gap_ns'],gap)
        self.last_start,self.last_end=start,end
        if end>=self.next_tick:
            extra=(end-self.next_tick)//self.cfg['interval_ns']
            r['missed_ticks']+=extra
            self.next_tick+=(extra+1)*self.cfg['interval_ns']
        return sample

    def final(self):
        try:
            if self.final_guard is not None: self.final_guard()
            sample=self.sample('final-root')
            if self.final_guard is not None: self.final_guard()
            self.check()
            return sample
        except BaseException as exc:
            raise self.latch(exc) from exc


def _send(sock, message):
    raw=json.dumps(message, allow_nan=False, separators=(',',':')).encode()
    require(len(raw)<=MAX_PACKET, 'handoff packet exceeds 49152 bytes')
    require(sock.send(raw, socket.MSG_NOSIGNAL)==len(raw), 'incomplete packet send')


def _receive(sock):
    raw, _, flags, _ = sock.recvmsg(MAX_PACKET)
    require(raw and not flags & socket.MSG_TRUNC, 'unexpected EOF or truncated packet')
    value=json.loads(raw)
    require(type(value) is list and len(value)==3, 'invalid supervision packet')
    return value


# Admitted ABI: native Linux x86-64 / glibc. __WALL includes clone children.
WALL = 0x40000000
OBSERVE = os.WEXITED | os.WNOHANG | os.WNOWAIT | WALL
TIMING = dict(interval_ns=100_000_000, max_scan_ns=150_000_000,
              max_gap_ns=500_000_000, grace_ns=250_000_000, reap_ns=500_000_000)
WORK_BLOCK = bytes(8192)
MAX_CHUNKS = 1_000_000
MAX_PARENT_POLL_NS = 1_000_000
_invoked_by = None


class Sigaction(ctypes.Structure):
    _fields_ = [('handler', ctypes.c_void_p), ('mask', ctypes.c_ulong * 16),
                ('flags', ctypes.c_int), ('restorer', ctypes.c_void_p)]


def _libc():
    require(os.uname().sysname=='Linux' and os.uname().machine=='x86_64' and
            os.confstr('CS_GNU_LIBC_VERSION').startswith('glibc ') and
            ctypes.sizeof(Sigaction)==152, 'unsupported kernel signal/wait ABI')
    lib=ctypes.CDLL(None,use_errno=True)
    lib.prctl.argtypes=[ctypes.c_int]+[ctypes.c_ulong]*4
    lib.prctl.restype=ctypes.c_int
    lib.sigaction.argtypes=[ctypes.c_int,ctypes.c_void_p,ctypes.POINTER(Sigaction)]
    lib.sigaction.restype=ctypes.c_int
    return lib


def _prctl(lib, op, value):
    if lib.prctl(op,value,0,0,0)!=0:
        error=ctypes.get_errno(); raise OSError(error,os.strerror(error))


def _flag(lib):
    value=ctypes.c_int(-1)
    _prctl(lib,37,ctypes.addressof(value))
    return value.value


def _wait_disposition(lib,before=None):
    sa=Sigaction()
    require(_checked_probe(before,lib.sigaction,signal.SIGCHLD,None,ctypes.byref(sa))==0 and
            sa.handler is None and not sa.flags & 2 and
            _checked_probe(before,signal.getsignal,signal.SIGCHLD)==signal.SIG_DFL and
            signal.SIGCHLD not in _checked_probe(before,signal.pthread_sigmask,signal.SIG_BLOCK,()),
            'true default unblocked SIGCHLD without SA_NOCLDWAIT required')


def _empty_wait():
    try: os.waitid(os.P_ALL,0,OBSERVE)
    except ChildProcessError as exc:
        if exc.errno==errno.ECHILD: return True
        raise
    return False  # both a waitable result and WNOHANG/None imply a child


def _status(fd,before=None):
    return dict(line.split(b':',1) for line in _read(fd,'status',32768,before).splitlines() if b':' in line)


def _namespace(fd,name):
    st=os.stat('ns/'+name,dir_fd=fd)
    return st.st_dev,st.st_ino


def _actor(fd,pid,cfg,terminal=False,*,retirement=False,before=None):
    fields=_status(fd,before)
    require(int(fields[b'Tgid'])==pid and fields[b'NSpid'].split()==[str(pid).encode()] and
            int(fields[b'TracerPid'])==0, 'unsupported TGID, PID namespace depth or tracer')
    for key,value in ((b'Uid',cfg['uid']),(b'Gid',cfg['gid'])):
        require(list(map(int,fields[key].split()))==[value]*4,'changed or privileged task credentials')
    require(not any(int(fields[k],16) for k in (b'CapInh',b'CapPrm',b'CapEff',b'CapAmb')),
            'privileged task is outside custody contract')
    require(_checked_probe(before,_namespace,fd,'pid')==cfg['pid_ns'] and
            _checked_probe(before,_namespace,fd,'user')==cfg['user_ns'],'task namespace differs from root')
    if not terminal and not retirement:
        require(_checked_probe(before,_namespace,fd,'pid_for_children')==cfg['pid_ns'],'future child namespace differs')
    return fields


def _terminal_task_names(account,pid,fd,check,*,retirement=False):
    check()
    with _scan_fd(account,pid,os.open('task',DIR,dir_fd=fd),retirement=retirement) as tasks:
        names=[]
        with _scan_entries(tasks,check) as entries:
            for entry in entries:
                name=entry.name
                require(len(names)<MAX_TIDS and 0<len(name)<=16 and name.isascii()
                        and name.isdecimal(),'terminal thread enumeration cap/identity')
                names.append(name)
        check()
        return names



def _diagnose_terminal_workers(fd, leader, expected_ppid, names, sample_cutoff):
    """Bounded observational evidence only; never a grant or departure proof."""
    observations = []
    end = min(sample_cutoff, clock() + 5_000_000)
    guard = _diagnostic_guard(end)
    for name in names[:4]:
        if name == str(leader) or not (0 < len(name) <= 16 and name.isascii() and name.isdecimal()):
            continue
        if clock() >= end:
            break
        tid = int(name)
        row = dict(tid=tid, result='unknown')
        observations.append(row)
        try:
            tfd = _checked_probe(guard, os.open, 'task/'+name, DIR, dir_fd=fd)
            probe_failed = False
            try:
                before, _ = _stat(tfd, tid, guard)
                fields = _status(tfd, guard)
                after, _ = _stat(tfd, tid, guard)
            except BaseException as error:
                probe_failed = True
                row['probe_error'] = dict(error=type(error).__name__,errno=getattr(error,'errno',None))
                if hasattr(error,'proc_read_cleanup'):
                    row['proc_read_cleanup'] = error.proc_read_cleanup
                raise
            finally:
                try: os.close(tfd)
                except OSError as error:
                    row['descriptor_close_error'] = dict(error=type(error).__name__,errno=error.errno)
                    if not probe_failed: raise
            state = fields[b'State'].split()[0].decode('ascii')
            if (clock() < end and before == after and before[0] == expected_ppid
                and int(fields[b'Tgid']) == leader and int(fields[b'Pid']) == tid
                and int(fields[b'PPid']) == expected_ppid
                and state in ('R','S','D','Z','T','t','X','x','K','W','P','I')
                and before[2] == (state in ('Z','X','x'))):
                row.update(state=state, start_ticks=before[1],
                           result='observed_terminal' if before[2] else 'observed_nonterminal')
            else:
                row['reason'] = 'identity_state_or_budget_inconclusive'
        except _DiagnosticCutoff:
            row['reason'] = 'identity_state_or_budget_inconclusive'
            break
        except GONE:
            row['reason'] = 'gone_during_read'
        except (OSError,ValueError,TypeError,KeyError,IndexError):
            row['reason'] = 'unreadable_or_unstable'
    return observations

def _publisher_proc_fd(a):
    # Retirement can retain the earlier incomplete scan while reusing the normal reap path.
    retiring=a.first_failure is not None
    return _scan_fd(a,a.owner,os.open('/proc/'+str(a.owner),DIR),retirement=retiring)


def _root_view(a, *, established=True, before=None):
    cfg=a.cfg
    require(_checked_probe(before,os.getpid)==a.owner and
            _checked_probe(before,os.listdir,'/proc/self/task')==[str(a.owner)],
            'exclusive single-thread publisher lost')
    _wait_disposition(cfg['lib'],before)
    with _checked_probe(before,_publisher_proc_fd,a) as fd:
        fields=_actor(fd,a.owner,cfg,before=before)
        require(int(fields[b'SigCgt'],16)==sum(1<<(int(s)-1) for s in CANCEL_SIGNALS),
                'unaccounted signal handler or missing cancellation handler')
        require(_stat(fd,a.owner,before=before)[0]==cfg['root_identity'],'publisher identity drift')
        raw=_read(fd,'task/%d/children'%a.owner,65536,before).split()
    if established: require(_checked_probe(before,_flag,cfg['lib'])==1,'invocation subreaper lost')
    require(len(raw)<=MAX_MEMBERS and len(set(raw))==len(raw),'direct child cap or duplicate')
    return [int(x) for x in raw]


def _open_fds():
    # listdir's transient directory FD is closed on return. This proof is only
    # used under the checked single-TID and nonmutating-handler premise.
    found=set()
    for name in os.listdir('/proc/self/fd'):
        fd=int(name)
        try: os.fstat(fd)
        except OSError as exc:
            if exc.errno==errno.EBADF: continue
            raise
        found.add(fd)
    return found


def _fd_identity(fd):
    st=os.fstat(fd)
    return [st.st_dev,st.st_ino,st.st_mode]


def _null(fd):
    st=os.fstat(fd)
    return stat.S_ISCHR(st.st_mode) and st.st_rdev==os.makedev(1,3)


def _setup(a):
    cfg=a.cfg
    require(os.geteuid()!=0 and len(set(os.getresuid()))==len(set(os.getresgid()))==1,
            'dedicated unprivileged publisher required')
    cfg.update(uid=os.geteuid(),gid=os.getegid(),lib=_libc())
    with _publisher_proc_fd(a) as root:
        ident=_stat(root,a.owner)[0]
        cfg.update(root_identity=ident,pid_ns=_namespace(root,'pid'),user_ns=_namespace(root,'user'))
        fs=(ctypes.c_long*32)()
        require(cfg['lib'].fstatfs(root,ctypes.byref(fs))==0 and fs[0]==0x9fa0 and
                __import__('namespace_boundary').check(cfg['pid_ns']) and os.readlink('/proc/thread-self')=='%d/task/%d'%(a.owner,a.owner),
                'expected native host PID namespace and authentic procfs')
    require(ident==(a.receipt['samples'][0]['members'][0]['ppid'],
                    a.receipt['samples'][0]['members'][0]['start_ticks'],False),'entry identity mismatch')
    require(not _root_view(a,established=False) and _empty_wait(), 'prior child or all-eligible wait debt')
    # Zero counters supplement, but cannot reconstruct, the reviewed no-prior-fork entry.
    require(not any(resource.getrusage(resource.RUSAGE_CHILDREN)), 'previously waited children of publisher')
    require(_flag(cfg['lib'])==0,'preexisting general subreaper is not a fresh publisher')
    mask=signal.pthread_sigmask(signal.SIG_BLOCK,())
    require(not mask & CANCEL_SIGNALS and all(callable(signal.getsignal(s)) and
            signal.getsignal(s) is not signal.default_int_handler for s in CANCEL_SIGNALS),
            'entry requires unblocked nonraising cancellation handlers')
    cfg['cpu']=sorted(os.sched_getaffinity(0)); cfg['nice']=os.getpriority(os.PRIO_PROCESS,0)
    cfg['as_limit']=resource.getrlimit(resource.RLIMIT_AS)
    _scheduler(0,cfg)
    require(len(cfg['cpu'])==1 and all(0<x<=2<<30 for x in cfg['as_limit']), 'entry CPU/AS not installed')
    declared=set(cfg['parent_only_fds']); actual=_open_fds()
    require(actual=={0,1,2}|declared and _null(0) and
            (fcntl.fcntl(0,fcntl.F_GETFL)&os.O_ACCMODE) in (os.O_RDONLY,os.O_RDWR) and
            not os.path.samestat(os.fstat(1),os.fstat(2)) and
            all(stat.S_ISFIFO(os.fstat(fd).st_mode) and
                (fcntl.fcntl(fd,fcntl.F_GETFL)&os.O_ACCMODE)==os.O_WRONLY for fd in (1,2)),
            'root FD contract: null stdin, external output pipes, declared parent-only FDs only')
    for fd in declared:
        st=os.fstat(fd)
        require(stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode)==0o600 and st.st_uid==cfg['uid'] and
                st.st_nlink==1 and not os.get_inheritable(fd) and
                (fcntl.fcntl(fd,fcntl.F_GETFL)&os.O_ACCMODE)==os.O_RDONLY,'invalid private lock FD')
    soft,_=resource.getrlimit(resource.RLIMIT_NOFILE)
    require(soft-len(actual)>=MAX_MEMBERS*(MAX_MEASUREMENTS+3)+32,'insufficient proc/pidfd headroom')
    a.receipt['entry_custody']=dict(pid=a.owner,tid=a.owner,uid=cfg['uid'],gid=cfg['gid'],pid_ns=cfg['pid_ns'],
            user_ns=cfg['user_ns'],entry_echild=True,prior_subreaper=0,subreaper_set_ns=None,
            scheduler='SCHED_OTHER',nice=cfg['nice'],cpu=cfg['cpu'],as_limit=cfg['as_limit'],
            fds={str(fd):_fd_identity(fd) for fd in sorted(actual)})


def _scheduler(pid,cfg,before=None):
    require(_checked_probe(before,os.sched_getscheduler,pid)==os.SCHED_OTHER and
            _checked_probe(before,os.getpriority,os.PRIO_PROCESS,pid)==cfg['nice'] and
            sorted(_checked_probe(before,os.sched_getaffinity,pid))==cfg['cpu'] and
            _checked_probe(before,resource.prlimit,pid,resource.RLIMIT_AS)==cfg['as_limit'],
            'scheduler, nice, CPU or AS changed')


def _pidfd_name(fd,pid,before=None):
    fields=dict(line.split(b':',1) for line in _read(None,'/proc/self/fdinfo/'+str(fd),8192,before).splitlines())
    expected=[str(pid).encode()]
    require(fields.get(b'Pid',b'').split()==fields.get(b'NSpid',b'').split()==expected and
            _checked_probe(before,os.readlink,'/proc/self/fd/'+str(fd))=='anon_inode:[pidfd]' and
            not int(fields[b'flags'],8)&os.O_EXCL, 'pidfd identity, namespace or group mismatch')


def _wait_row(pid,status,usage):
    # Keep a consumed kernel observation even if its return timestamp fails.
    require(os.WIFEXITED(status) or os.WIFSIGNALED(status),'nonterminal targeted wait')
    return dict(pid=pid,status=status,exitcode=os.waitstatus_to_exitcode(status),returned_ns=None,
                ru_maxrss_bytes=usage.ru_maxrss*1024,user_seconds=usage.ru_utime,system_seconds=usage.ru_stime)


class DirectPin:
    """Two independent pins and kernel wait eligibility. Never opens a signal target by ancestry alone."""
    def __init__(self,pid,proc,handle,before=None):
        self.pid,self.proc,self.handle=pid,proc,handle
        self.proc_id=_checked_probe(before,_fd_identity,proc)
        self.handle_id=_checked_probe(before,_fd_identity,handle)
        if before is not None: before()
        self.birth=_stat(proc,pid,before)[0][1]

    def proof(self,a,before=None):
        return self._proof(a,before,retirement=False)

    def retirement_proof(self,a,before=None):
        # Cleanup alone may stop an owned group that is not yet waitable.
        return self._proof(a,before,retirement=True)

    def _proof(self,a,before,*,retirement):
        pid=self.pid
        require(_checked_probe(before,_fd_identity,self.proc)==self.proc_id and
                _checked_probe(before,_fd_identity,self.handle)==self.handle_id and
                os.path.samestat(_checked_probe(before,os.fstat,self.proc),
                                 _checked_probe(before,os.stat,'/proc/'+str(pid),follow_symlinks=False)),
                'changed proc pin or pidfd')
        if before: before()
        _pidfd_name(self.handle,pid,before)
        if before: before()
        info,_=_stat(self.proc,pid,before)
        require(info[:2]==(a.owner,self.birth), 'not the pinned direct child of this root')
        if before: before()
        terminal=os.waitid(os.P_PIDFD,self.handle,OBSERVE)
        if terminal is not None:
            require(terminal.si_pid==pid and terminal.si_code in (os.CLD_EXITED,os.CLD_KILLED,os.CLD_DUMPED),
                    'unexpected targeted wait eligibility')
        if before: before()
        # A leader may exit after the initial stat. Cleanup targets only the
        # already pinned group; its future-child namespace cannot authorize any grant.
        _actor(self.proc,pid,a.cfg,terminal=terminal is not None,retirement=retirement,before=before)
        if info[2] and not (retirement and terminal is None):
            names=_terminal_task_names(a,pid,self.proc,before if before is not None else a.check,
                                       retirement=retirement)
            require(names==[str(pid)],'exited leader with possible living worker threads')
            require(terminal is not None, 'exited leader without terminal group wait')
        if before: before()
        require(_stat(self.proc,pid,before)[0][:2]==(a.owner,self.birth),'direct parent or birth changed')
        if before: before()
        _pidfd_name(self.handle,pid,before)
        return dict(pid=pid,ppid=a.owner,start_ticks=self.birth,proc_dev=self.proc_id[0],proc_ino=self.proc_id[1],
                    pidfd_dev=self.handle_id[0],pidfd_ino=self.handle_id[1],pid_ns=a.cfg['pid_ns'],
                    terminal=terminal is not None,eligible_by_pidfd=True,all_child_options=OBSERVE)


def _units(memory):
    # A single aligned native uint64 writer on the checked x86-64 ABI. No FD,
    # process, service, lock or notification is used to measure progress.
    return ctypes.c_uint64.from_buffer(memory).value


def _busy_chunk(memory):
    counter=ctypes.c_uint64.from_buffer(memory)
    require(counter.value < MAX_CHUNKS,'bounded startup work exhausted')
    hashlib.sha256(WORK_BLOCK).digest()
    if not counter.value: ctypes.c_uint64.from_buffer(memory,8).value=clock()
    counter.value+=1


def _reserve(cfg,now,deadline):
    # Even if a dispatch lands just after a tick, there must be room for the
    # entire next regulated scan followed by the ONE inclusive retirement.
    require(now+cfg['interval_ns']+cfg['max_scan_ns']+cfg['reap_ns'] < deadline,
            'dispatch lacks next-scan and shared cleanup reserve')

def _grant_reserve(cfg, now, sample_start, deadline):
    _reserve(cfg, now, deadline)
    require(now + cfg['interval_ns'] + cfg['max_scan_ns'] <= sample_start + cfg['max_gap_ns'],
            'dispatch lacks next scan freshness reserve')


def _accept_exchange_grant(kind, packet, sequence, cfg, requested, now, cutoff, deadline):
    op, n, stamp = packet
    require(op == 'grant' and type(n) is int and n == sequence, 'invalid grant sequence')
    if kind in ('ask', 'validate-helper'):
        require(type(stamp) is list and len(stamp) == 2, 'missing grant sample interval')
        sample_start, sample_end = stamp
        require(type(sample_start) is int and type(sample_end) is int
                and requested <= sample_start <= sample_end <= now < cutoff, 'stale or invalid admission')
        _grant_reserve(cfg, now, sample_start, deadline)
    else:
        require(kind == 'done' and type(stamp) is int and requested <= stamp <= now < cutoff,
                'stale or invalid admission')


def _child(body,sock,root,root_handle,wake_write,cfg,deadline,lib,setup_stage):
    setup_stage[0]="parent_death_signal"
    _prctl(lib,1,signal.SIGKILL)  # PDEATHSIG is only an original-body backstop.
    owner=os.getpid()
    def viable():
        require(os.getppid()==root and not select.select([root_handle],[],[],0)[0], 'accounting parent lost')
        require(clock()<deadline-cfg['reap_ns'], 'phase deadline cleanup reserve reached in body')
    setup_stage[0]="parent_and_descriptors"
    viable()
    for fd in cfg['parent_only_fds']: os.close(fd)
    null=os.open('/dev/null',os.O_RDWR|os.O_CLOEXEC|os.O_NOFOLLOW)
    try:
        require(_null(null),'unexpected null device')
        for fd in range(3): os.dup2(null,fd)
    finally: os.close(null)
    require(_flag(lib)==0 and _open_fds()=={0,1,2,sock.fileno(),root_handle,wake_write},
            'unrestricted child or unexpected inherited FD')
    setup_stage[0]="scheduler_and_signals"
    _scheduler(0,cfg)
    sigs=[]
    def cancel(sig, frame):
        if not sigs: sigs.append(sig)
    for sig in CANCEL_SIGNALS: signal.signal(sig,cancel)
    signal.set_wakeup_fd(wake_write,warn_on_full_buffer=False)
    attached=True
    def detach():
        nonlocal attached
        if attached:
            attached=False
            try:
                signal.set_wakeup_fd(-1); sock.close(); os.close(root_handle); os.close(wake_write)
            except BaseException:
                os._exit(125)  # an at-fork callback exception alone would be ignored
    os.register_at_fork(after_in_child=detach)
    signal.pthread_sigmask(signal.SIG_UNBLOCK,CANCEL_SIGNALS)
    seq=0; failure=None
    peer_status=select.poll(); peer_status.register(sock,select.POLLERR|select.POLLHUP|select.POLLRDHUP)
    def check_alive():
        nonlocal failure
        if failure is not None: raise failure
        try:
            require(os.getpid()==owner,'body identity changed')
            viable()
            require(not sigs,'body cancellation')
            require(cfg['cancelled']() is None and not sigs,'body cancellation')
            require(not peer_status.poll(0),'decision channel closed or failed')
            require(not sigs,'body cancellation')
        except BaseException as exc:
            failure=exc; raise
    def exchange(kind,value):
        nonlocal seq,failure
        try:
            check_alive()
            if kind=='ask':
                require(type(value) is str and 0<len(value)<=64 and value.isascii() and value.isprintable(),
                        'invalid admission label')
            start=clock(); cutoff=min(deadline,start+cfg['max_gap_ns'])
            _send(sock,[kind,seq+1,value]); seq+=1
            ready=select.select([sock,root_handle],[],[],max(0,cutoff-clock())/1e9)[0]
            require(sock in ready and root_handle not in ready,'admission timeout or parent loss')
            packet=_receive(sock)
            check_alive(); now=clock()
            if kind=='hello':
                op,n,stamp=packet
                require((op,n,stamp)==('bootstrap',1,cfg['tick']) and now<stamp,'late or invalid restricted bootstrap')
            else:
                _accept_exchange_grant(kind,packet,seq,cfg,start,now,cutoff,deadline)
                if kind in ('ask','validate-helper'):
                    policy=cfg['split_write']
                    if kind=='ask' and value in ('capture','install') and policy is not None:
                        _accept_split_grant(sock,seq,now,policy)
                    sample_start,_=packet[2]
                    check_alive()
                    _grant_reserve(cfg,clock(),sample_start,deadline)
        except BaseException as exc:
            if failure is None: failure=exc
            raise failure
    setup_stage[0]=None
    try:
        exchange('hello',None)
        transfer_end=cfg['tick']+cfg['interval_ns']
        memory=cfg['memory']
        while True:
            check_alive()
            require(clock()<transfer_end,'busy gate missed its transfer tick')
            if select.select([sock],[],[],0)[0]: break
            for _ in range(8): _busy_chunk(memory)
        op,n,stamp=_receive(sock)
        check_alive(); now=clock()
        require(op=='grant' and n==1 and type(stamp) is int and cfg['tick']<=stamp<=now<=transfer_end,
                'stale or invalid busy admission')
        _reserve(cfg,now,deadline)
        memory.close()
        admitted=clock()
        require(admitted<=transfer_end,'late transfer to body callable')
        _send(sock,['started',1,admitted])
        def admit(label): return exchange('ask',label)
        def before_validate_helper():
            require(cfg['validate_helper_remeasurement'] is True,'helper channel not enabled for this phase')
            return exchange('validate-helper',None)
        admit.before_validate_helper=before_validate_helper
        admit.check_alive=check_alive
        check_alive()
        dispatch=clock()
        require(dispatch<=transfer_end,'body callable dispatch missed transfer tick')
        _reserve(cfg,dispatch,deadline)
        payload=body(admit)
        exchange('done',payload)
        return 0
    except BaseException as exc:
        primary=failure if failure is not None else exc
        try: _send(sock,['error',seq+1,type(primary).__name__+': '+str(primary)[:1024]])
        except BaseException: pass
        return 1


def _child_fds(child,before=None):
    cfg=child.a.cfg; base='/proc/%d/fd/'%child.pid
    expected=cfg['child_fds']
    require({int(s) for s in _checked_probe(before,os.listdir,base)}=={0,1,2}|expected.keys(),'unexpected original-body FD')
    for fd in range(3):
        st=_checked_probe(before,os.stat,base+str(fd))
        require(stat.S_ISCHR(st.st_mode) and st.st_rdev==os.makedev(1,3),'body inherited publisher stdio')
    for fd,identity in expected.items():
        st=_checked_probe(before,os.stat,base+str(fd))
        flags=_read(None,'/proc/%d/fdinfo/%d'%(child.pid,fd),8192,before)
        mode=int(next(line.split()[1] for line in flags.splitlines() if line.startswith(b'flags:')),8)
        require(identity==[st.st_dev,st.st_ino,st.st_mode] and mode&os.O_CLOEXEC,'unexpected transferable supervision FD')
    return sorted(expected)


class Custody:
    def __init__(self,a):
        self.a=a; self.pid=None; self.handle=None; self.pin=None; self.waited=False
        self.launch_state='awaiting hello'; self.set_here=False
        self.peer_eof=False; self.wake_eof=False

    def launch_witness(self,before=None):
        require(self.launch_state=='checking hello' and not self.waited and self.pin is not None,
                'launch barrier or original child custody lost')
        proof=self.pin.proof(self.a,before)
        require(not proof['terminal'] and self.handle==self.pin.handle,'original body exited or pidfd changed')
        _scheduler(self.pid,self.a.cfg,before); _scheduler(0,self.a.cfg,before)
        proof['private_fds']=_child_fds(self,before)
        if before is not None: before()
        return dict(pid=self.pid,dev=proof['pidfd_dev'],ino=proof['pidfd_ino'],proof=proof)

    def reap(self,cutoff,*,start_before=None):
        if self.waited:
            row=self.a.receipt['body_wait4']
            require(row and type(row['returned_ns']) is int and row['returned_ns']<=cutoff,'missing timely original receipt')
            return True
        def before(): require(clock()<cutoff,'original wait cutoff exhausted')
        a=self.a; before(); _root_view(a,before=before); before()
        if start_before is not None and clock()>=start_before: return False
        # The known result of our only fork, with auto-reap and other waiters
        # excluded. It stays valid even if post-fork pidfd acquisition failed.
        pid,status,usage=os.wait4(self.pid,os.WNOHANG|WALL)
        if pid:
            require(pid==self.pid,'different original-body wait')
            row=_wait_row(pid,status,usage)
            self.waited=True; a.receipt['body_wait4']=row
        returned=clock()
        if pid: row['returned_ns']=returned
        require(returned<=cutoff,'late original body wait4')
        return self.waited

    def wait_until(self,until,cutoff):
        while clock()<until:
            if self.reap(cutoff,start_before=until): return True
            left=until-clock()
            if left>0: select.select([],[],[],min(left,3_000_000)/1e9)
        return False

    def streams(self,sock,wake,cutoff,*,refusal):
        for channel in ('wake','peer'):
            self._drain_stream(channel,sock,wake,cutoff,refusal=refusal)
        require(clock()<=cutoff,'producer EOF observed late')

    def _drain_stream(self,channel,sock,wake,cutoff,*,refusal):
        # A half-close revoked grants; the independent read half remains a
        # real EOF witness. EAGAIN on a surviving writer never means EOF.
        if getattr(self,channel+'_eof'): return
        for _ in range(16):
            require(clock()<cutoff,'producer drain cutoff exhausted')
            if channel=='wake': raw=os.read(wake,4096)
            else:
                try:
                    raw=sock.recv(MAX_PACKET)
                except ConnectionResetError as exc:
                    if not refusal or exc.errno!=errno.ECONNRESET:
                        raise
                    # An unread queued grant can reset the peer before EOF.
                    ret=self.a.receipt['retirement']
                    ret['peer_resets']=ret.get('peer_resets',0)+1
                    continue
            if not raw:
                if channel=='peer':
                    eof_flags=select.POLLRDHUP|select.POLLHUP
                    poll=select.poll(); poll.register(sock,eof_flags)
                    require(any(flags & eof_flags for _,flags in poll.poll(0)),'empty packet without peer EOF')
                require(clock()<=cutoff,'producer EOF observed late')
                setattr(self,channel+'_eof',True); return
            require(refusal,'unexpected producer data at terminal handoff')
        raise ValueError('producer drain evidence cap')

    def retire(self,sock,wake):
        a=self.a; r=a.receipt
        t0=r['failure_ns']
        no_launch=self.pid is None and not self.set_here
        if t0 is None:
            grace=end=None
        else:
            grace=min(a.deadline,t0+a.cfg['grace_ns']); end=min(a.deadline,t0+a.cfg['reap_ns'])
        ret=r['retirement']=dict(status='RETIREMENT_UNCONFIRMED',quarantine=True,grace_ns=grace,cutoff_ns=end,
                adoptees=[],all_eligible_echild=False,wake_eof=False,peer_eof=False)
        r['quarantine']=True
        if no_launch:
            ret['status']='NO_LAUNCH'; return
        require(end is not None,'missing original refusal timestamp')
        def time_left(): require(clock()<end,'shared retirement cutoff exhausted')
        def in_bound(): require(clock()<=end,'late retirement evidence')
        retirement_error=None
        def secondary(error):
            r['cleanup'].append('secondary: '+repr(error)[:512])
            _record_proc_read_cleanup(r,error)
        @contextmanager
        def independent_check():
            nonlocal retirement_error
            if retirement_error is not None:
                try: now=clock()
                except (OSError,ValueError) as error:
                    secondary(error)
                    raise retirement_error from error
                if now>=end: raise retirement_error
            try:
                yield
            except (ValueError,OSError) as error:
                if retirement_error is None:
                    retirement_error=error
                else:
                    secondary(error)
        if self.pid is not None:
            try:
                if not self.waited and clock()<grace:
                    self.wait_until(grace,end)
                if not self.waited:
                    time_left()
                    if not self.reap(end) and self.pin is not None:
                        try:
                            _root_view(a,before=time_left); proof=self.pin.retirement_proof(a,time_left)
                        except (ValueError,OSError) as exc:
                            _record_proc_read_cleanup(r, exc)
                            time_left()
                            r['cleanup'].append('no proven original pidfd stop: '+str(exc)[:256])
                        else:
                            if not proof['terminal']:
                                time_left(); ret['body_stop_ns']=clock()
                                require(grace<=ret['body_stop_ns']<end,'body stop outside shared window')
                                try: signal.pidfd_send_signal(self.pin.handle,signal.SIGKILL)
                                except ProcessLookupError: pass
                                in_bound()
                    if not self.waited: require(self.wait_until(end,end),'missing original terminal wait4')
                original=r['body_wait4']
                require(original and type(original['returned_ns']) is int and original['returned_ns']<=end,
                        'missing timely original receipt')
            except (ValueError,OSError) as error:
                original=r['body_wait4']
                if not self.waited or not original or original['returned_ns'] is not None:
                    raise
                # The terminal wait was consumed. Never retry or backdate it.
                # A fresh clock can still admit work on other proven children.
                retirement_error=error
            try:
                if retirement_error is not None: time_left()
                candidate_error=self.drain_adoptees(ret,time_left,in_bound)
            except (ValueError,OSError) as error:
                if retirement_error is None: raise
                secondary(error)
                raise retirement_error from error
            if retirement_error is None: retirement_error=candidate_error
            elif candidate_error is not None: secondary(candidate_error)
            for channel in ('wake','peer'):
                with independent_check():
                    self._drain_stream(channel,sock,wake,end,refusal=True)
                ret[channel+'_eof']=getattr(self,channel+'_eof')
            with independent_check():
                a.check_previous({a.owner:(None,None)},before=time_left)
                in_bound(); ret['prior_pins_checked']=True
        with independent_check():
            time_left(); require(not _root_view(a,before=time_left),'remaining direct child debt')
            time_left(); require(_empty_wait(),'remaining kernel child debt'); in_bound()
            ret['all_eligible_echild']=True
        if retirement_error is not None:
            raise retirement_error
        time_left(); _prctl(a.cfg['lib'],36,0)
        require(_flag(a.cfg['lib'])==0,'could not restore invocation-local subreaper'); in_bound()
        self.set_here=False
        ret.update(status='REFUSED_RETIRED' if self.pid is not None else 'NO_LAUNCH',quarantine=False,
                   returned_ns=clock())
        if ret['returned_ns']>end:
            ret.update(status='RETIREMENT_UNCONFIRMED',quarantine=True); raise ValueError('late retirement return')
        r['quarantine']=False

    def drain_adoptees(self,ret,time_left,in_bound):
        a=self.a; active={}; identities=set()
        refused=set()
        attempted=0
        first_error=None
        guard_error=None
        def remember(error):
            nonlocal first_error
            if first_error is None:
                first_error=error
            elif error is not first_error:
                a.receipt['cleanup'].append('secondary: '+repr(error)[:512])
                _record_proc_read_cleanup(a.receipt,error)
        def proof_time_left():
            nonlocal guard_error
            try: time_left()
            except (OSError,ValueError) as error:
                guard_error=error
                raise
        @contextmanager
        def candidate_proof(pid,fds):
            try:
                yield
            except (ValueError,OSError) as error:
                if error is guard_error or (isinstance(error,OSError) and error.errno not in
                        (errno.EIO,errno.EACCES,errno.EPERM,errno.ENOENT,errno.ESRCH,errno.ECHILD,errno.ESTALE)):
                    raise
                remember(error)
                refused.add(pid)
                active.pop(pid,None)
                ret.setdefault('unproven_candidates',[]).append(dict(pid=pid,error=repr(error)[:512],
                                                                     errno=getattr(error,'errno',None)))
                # Unwind with the refusal active so each pin close remains secondary.
                fds.__exit__(type(error),error,error.__traceback__)
        def finish_drain(exc_type,later_error,traceback):
            if first_error is None or later_error is first_error or not isinstance(later_error,Exception): return
            remember(later_error)
            raise first_error
        with ExitStack() as all_pins:
            all_pins.push(finish_drain)
            for turn in range(512):
                time_left(); candidates=_root_view(a,before=time_left); time_left()
                ret['outstanding_candidates']=candidates
                if _empty_wait():
                    require(not candidates and not active,'ECHILD conflicts with outstanding direct debt')
                    in_bound()
                    return first_error
                require(candidates and active.keys()<=set(candidates),'direct enumeration disagrees with kernel wait')
                if refused.issuperset(candidates):
                    # No remaining candidate is safe to target. Preserve the first
                    # refusal while the caller checks independent EOF and identity evidence.
                    return first_error
                for pid in candidates:
                    time_left()
                    if pid in refused: continue
                    if pid not in active:
                        attempted+=1
                        require(attempted<MAX_MEMBERS,'distinct owned group cap')
                        # The number is only a candidate. Until proof succeeds
                        # neither signal delivery nor a consuming wait is legal.
                        fds=all_pins.enter_context(ExitStack())
                        with candidate_proof(pid,fds):
                            proc=fds.enter_context(_scan_fd(a,pid,os.open('/proc/'+str(pid),DIR),retirement=True))
                            proof_time_left()
                            handle=fds.enter_context(_scan_fd(a,pid,os.pidfd_open(pid,0),retirement=True))
                            pin=DirectPin(pid,proc,handle,proof_time_left)
                            proof_time_left(); proof=pin.retirement_proof(a,proof_time_left)
                        if pid in refused: continue
                        in_bound()
                        key=(pid,pin.birth,*pin.proc_id[:2]); require(key not in identities,'duplicate retired identity')
                        identities.add(key)
                        row=dict(proof=proof,verified_ns=clock()); ret['adoptees'].append(row)
                        active[pid]=pin,row,fds
                    pin,row,fds=active[pid]
                    time_left()
                    with candidate_proof(pid,fds):
                        proof=pin.retirement_proof(a,proof_time_left)
                    if pid in refused: continue
                    in_bound()
                    if proof['terminal']:
                        time_left(); who,status,usage=os.wait4(pid,os.WNOHANG|WALL)
                        require(who==pid,'targeted reap returned no matching child')
                        row['wait4']=_wait_row(who,status,usage)
                        del active[pid]
                        try: row['wait4']['returned_ns']=clock()
                        except (ValueError,OSError) as error:
                            # Preserve the consumed wait and close its pins. Every
                            # subsequent candidate starts with a fresh time check.
                            remember(error)
                        else: in_bound()
                        try: fds.close()
                        except OSError as error:
                            # The wait consumed this candidate. Do not reopen or retry its pins.
                            row['pin_close_error']=repr(error)[:512]
                            remember(error)
                    elif clock()>=ret['grace_ns'] and 'stop_ns' not in row:
                        time_left(); row['stop_ns']=clock()
                        require(row['stop_ns']<ret['cutoff_ns'],'adoptee stop cutoff exhausted')
                        try: signal.pidfd_send_signal(pin.handle,signal.SIGKILL)
                        except ProcessLookupError: row['stop_errno']=errno.ESRCH
                        in_bound()
                if active:
                    time_left(); until=ret['cutoff_ns']; now=clock()
                    if now<ret['grace_ns']: until=min(until,ret['grace_ns'])
                    # A new wave becomes direct only through a parent exit.
                    select.select([p.handle for p,_,_ in active.values()],[],[],min(.004,max(0,until-now)/1e9))
            raise ValueError('bounded direct-child drain pass cap')

def _live_gate(a,child,wake):
    require(_root_view(a)==[child.pid], 'unexpected direct child before grant')
    require(not child.waited and not child.pin.proof(a)['terminal'],'original child not live before grant')
    poll=select.poll(); poll.register(wake,select.POLLIN|select.POLLHUP|select.POLLERR)
    require(not poll.poll(0),'child cancellation or EOF before grant')
    return a.check()


def _require_helper_pair(sample, owner, body):
    rows=sample['members']
    require(sample['member_count']==len(rows)==2 and {row['pid'] for row in rows}=={owner,body}
            and all(row['exited'] is False for row in rows)
            and next((row['ppid'] for row in rows if row['pid']==body),None)==owner,
            'helper gate did not prove original live pair')


def _split_capture_install_gate(a, label, sequence, sample, sent_at):
    """Uses the already authenticated control channel; no additional process or FD."""
    cfg=a.cfg
    policy=cfg['split_write']
    if policy is None or label not in ('capture','install'):
        return
    events=a.receipt['split_write_grants']
    i=len(events)
    require(i<2 and label==('capture','install')[i], 'out of order or replayed split write')
    # The canonical lock probe belongs to the parent; it may only observe, never fork.
    require(policy['lock_held']() is True, 'split canonical lock custody lost')
    a.check()
    require(sample['complete'] is True and type(sequence) is int
            and policy['before_retired_ns']<sample['start_ns']<=sample['end_ns']<=sent_at<policy['cutoff_ns']
            and (not events or events[-1]['sent_ns']<sent_at),'stale or unbound split write')
    return dict(label=label, sequence=sequence, sample_sequence=sample['sequence'],
                input_sha256=policy['before_sha256'])

def _accept_split_grant(sock, sequence, received_ns, policy):
    require(received_ns<policy['cutoff_ns'],'split writer received expired permission')
    _send(sock,['split-accepted',sequence,received_ns])


def _confirm_split_grant(record, sequence, received_ns, policy, observed_ns):
    grants=record.get('split_write_grants')
    require(policy is not None and grants,'unexpected split acceptance')
    grant=grants[-1]
    require(type(sequence) is int and sequence==grant['sequence'] and grant['accepted_ns'] is None
            and type(received_ns) is int and grant['sent_ns']<=received_ns<policy['cutoff_ns']
            and received_ns<=observed_ns,'invalid or duplicate split acceptance')
    grant['accepted_ns']=received_ns


def _acknowledge_grant(sock, n, stamp, *, done, policy, record, split_grant=None):
    if done:
        require(policy is None or (len(record['split_write_grants'])==2
                and all(type(g.get('accepted_ns')) is int for g in record['split_write_grants'])),
                'missing split write grant')
    if split_grant is not None:
        sending=clock()
        require(sending<policy['cutoff_ns'],'split grant expired before send')
    _send(sock,['grant',n,stamp])
    if split_grant is not None:
        # Delivery can precede send() returning. The child's timestamp decides
        # acceptance. Until its sequenced acknowledgement arrives, it may have acted.
        split_grant.update(sent_ns=sending,send_return_ns=None,accepted_ns=None)
        record['split_write_grants'].append(split_grant)
        split_grant['send_return_ns']=clock()


def _prove_closing_exit(a,child):
    cutoff=min(a.active_scan['start_ns']+a.cfg['max_scan_ns'],
               a.last_start+a.cfg['max_gap_ns'],a.deadline-a.cfg['reap_ns'])
    now=a.check()
    while True:
        remaining=cutoff-now
        require(remaining>=0,'closing observation expired')
        # Recheck cancellation and the cutoff between waits, including after preemption.
        wait_ns=min(remaining,MAX_PARENT_POLL_NS)
        ready=select.select([child.handle],[],[],wait_ns/1e9)[0]
        now=a.check()
        if child.handle in ready:
            break
        require(wait_ns<remaining,'closing body not terminal within scan budget')
    require(now<=cutoff,'closing body not terminal within scan budget')
    def before_read():
        require(a.check()<cutoff,'late closing terminal proof')
    proof=child.pin.proof(a,before_read)
    before_read()
    terminal=os.waitid(os.P_PIDFD,child.handle,OBSERVE)
    require(proof['terminal'] and terminal is not None and terminal.si_pid==child.pid and
            terminal.si_code==os.CLD_EXITED and terminal.si_status==0,'post-done terminal proof refused')
    checked=a.check()
    require(checked<=cutoff,'late closing terminal proof')
    return dict(pid=child.pid,start_ticks=child.pin.birth,checked_ns=checked,proof=proof)


def _body_packet(sock,sequence):
    kind,n,value=_receive(sock)
    if kind=='error':
        require(type(n) is int and n==sequence+1,'out-of-sequence error')
        raise ValueError('body error: '+str(value)[:1200])
    return kind,n,value


def _monitor(a,child,sock,wake):
    cfg=a.cfg; tick=cfg['tick']; transfer=tick+cfg['interval_ns']
    sequence=0; done=False; payload=None; r=a.receipt
    while True:
        a.check()
        waiting=child.launch_state in ('awaiting hello','restricted')
        due=tick if waiting else a.next_tick
        until=min(due,a.deadline-cfg['reap_ns'],a.last_start+cfg['max_gap_ns'])
        channels=[child.handle] if done and child.wake_eof else [wake,child.handle]
        if not done: channels.append(sock)
        # Prepare the descriptors before sampling the remaining wait budget.
        wait_ns=min(MAX_PARENT_POLL_NS,max(0,until-clock()))
        ready=select.select(channels,[],[],wait_ns/1e9)[0]
        now=a.check()
        if (now>=due and child.handle not in ready and
                (done or (child.launch_state=='awaiting start receipt' and sock not in ready))):
            # The timed poll can miss a just-queued start receipt or terminal
            # exit. Refresh once before the due census, retaining cancellation
            # precedence and authenticating any start receipt below.
            ready=set(ready).union(select.select(channels,[],[],0)[0])
            now=a.check()
        if wake in ready:
            data=os.read(wake,4096)
            require(not data, 'body cancellation signal '+str(list(data[:8])))
            child.wake_eof=True
            require(done or sock in ready,'body lost before complete handoff')
        if child.launch_state=='awaiting hello': require(now<tick,'missed fixed restricted startup tick')
        if child.launch_state=='restricted' and now>=tick:
            require(now<transfer,'missed busy scan slot')
            h=r['headroom_attempt']; a.progress=cfg['memory']
            try: sample=a.sample('busy-admission',child.pid,closing=True)
            finally: a.progress=None
            require(__import__('headroom_diagnostic').evaluate(sample,h),
                    'no proved work across complete busy rooted/global scan')
            require(tick<=sample['start_ns']<=sample['end_ns']<=transfer,'busy scan missed 100 ms headroom')
            now=_live_gate(a,child,wake); _scheduler(child.pid,cfg); _scheduler(0,cfg)
            _reserve(cfg,now,a.deadline)
            require(a.next_tick==transfer and transfer+cfg['max_scan_ns']<=a.last_start+cfg['max_gap_ns'],
                    'next scheduled scan lost or outside freshness')
            h.update(scan_sequence=sample['sequence'],scan_cpu_ns=sample['scan_cpu_ns'],full_rooted_global=True,
                     body_pid=child.pid,nice=cfg['nice'],work_block_bytes=len(WORK_BLOCK))
            now=a.check(); require(now<transfer,'late busy permission')
            h['sent_ns']=now
            _send(sock,['grant',1,sample['end_ns']])
            # The child can accept a queued grant before the parent resumes.
            h['send_return_ns']=clock()
            child.launch_state='awaiting start receipt'
            cfg['memory'].close()
        if child.launch_state=='awaiting start receipt' and sock in ready:
            kind,n,value=_body_packet(sock,sequence)
            h=r['headroom_attempt']
            require(kind=='started' and type(n) is int and n==1 and type(value) is int and
                    h['scan_end_ns']<=h['sent_ns']<=value<=transfer and value<=clock(),
                    'invalid first real dispatch receipt')
            h['child_dispatch_ns']=value
            child.launch_state='released'
            ready=set(ready)-{sock}
            now=a.check()
        if not waiting and now>=due and child.handle not in ready:
            a.closing_body_pid=child.pid if done and cfg.get('readonly_collector_group_recheck') is True else None
            try:
                a.sample('periodic',child.pid,
                         _periodic_capability=(_PERIODIC_REMEASUREMENT_CAPABILITY
                                               if child.launch_state=='released' and not done else None))
            except ClosingBodyExit as observed:
                # Do not treat the interrupted census as a completed sample.
                require(a.closing_body_pid==child.pid and tuple(observed.args)==(child.pid,child.pin.birth),
                        'post-done body identity differs')
                r['closing_terminal_observation']=_prove_closing_exit(a,child)
                a.active_scan=None
                ready=set(ready)|{child.handle}
            finally:
                a.closing_body_pid=None
        if sock in ready:
            kind,n,value=_body_packet(sock,sequence)
            if kind=='split-accepted':
                require(child.launch_state=='released' and n==sequence,'misplaced split acceptance')
                _confirm_split_grant(r,n,value,cfg['split_write'],a.check())
                continue
            grants=r.get('split_write_grants')
            require(not grants or grants[-1]['accepted_ns'] is not None,'missing split acceptance')
            require(type(n) is int and n==sequence+1, 'out-of-sequence supervision packet')
            require((sequence==0 and kind=='hello' and value is None and child.launch_state=='awaiting hello') or
                    (sequence>0 and kind in ('ask','done','validate-helper') and child.launch_state=='released'), 'invalid handoff state')
            helper = kind=='validate-helper'
            require(not helper or (cfg['validate_helper_remeasurement'] is True and value is None),
                    'unexpected authenticated helper channel')
            sequence=n
            label={'hello':'body-start','done':'body-handoff','validate-helper':'helper'}.get(kind,value)
            require(type(label) is str and 0<len(label)<=64 and label.isascii() and label.isprintable(),
                    'invalid checkpoint label')
            if kind=='hello':
                child.launch_state='checking hello'
                sample=a.sample(label,child.pid,closing=True,launch=child)
                proof=child.launch_witness(); signal.pidfd_send_signal(child.handle,0)
                now=_live_gate(a,child,wake); _reserve(cfg,now,a.deadline)
                require(now<tick and a.next_tick==tick,'missed fixed restricted startup tick')
                began=clock(); require(began<tick,'restricted grant expired')
                _send(sock,['bootstrap',1,tick]); sent=clock()
                # The child checks receipt before tick. The busy census also
                # verifies its first chunk; send return is only a parent timestamp.
                child.launch_state='restricted'
                r['launch_grant']=dict(sequence=n,sample_sequence=sample['sequence'],stamp_ns=sample['end_ns'],
                                       scope='in-memory nonforking bootstrap only',pidfd=proof['ino'])
                r['headroom_attempt']=dict(tick_ns=tick,transfer_cutoff_ns=transfer,bootstrap_begin_ns=began,bootstrap_sent_ns=sent)
            else:
                if n==2:
                    # The first authenticated body checkpoint or handoff proves
                    # the child passed its post-started deadline check.
                    h=r['headroom_attempt']
                    h['child_admitted_ns']=h['child_dispatch_ns']
                    r['headroom_admission']=dict(h,body_evidence=dict(kind=kind,sequence=n))
                if helper:
                    _live_gate(a,child,wake)
                    sample=a.sample(label,child.pid,_helper_capability=_VALIDATE_HELPER_CAPABILITY,
                                    _helper_sequence=n)
                    _require_helper_pair(sample,a.owner,child.pid)
                else:
                    sample=a.sample(label,child.pid,closing=kind=='done')
                now=_live_gate(a,child,wake)
                stamp=sample['end_ns']
                if kind in ('ask','validate-helper'):
                    _grant_reserve(cfg,now,sample['start_ns'],a.deadline)
                    stamp=[sample['start_ns'],sample['end_ns']]
                policy=cfg['split_write']
                split_grant=None
                if kind=='ask' and policy is not None and label in ('capture','install'):
                    split_grant=_split_capture_install_gate(a,label,n,sample,clock())
                if kind in ('ask','validate-helper'):
                    a.check()
                _acknowledge_grant(sock,n,stamp,done=kind=='done',policy=policy,record=r,
                                   split_grant=split_grant)
                if kind=='done':
                    done=True; payload=value
        if child.handle in ready:
            require(child.reap(a.deadline),'pidfd ready without original wait4 exit')
            require(done and r['body_wait4']['exitcode']==0,'incomplete or failed body exit')
            require(r['body_wait4']['ru_maxrss_bytes']<=a.limit,'separate waited body RSS exceeds limit')
            a.work_active=False
            require(not _root_view(a) and _empty_wait(),'outstanding direct child after original wait4')
            child.echild_ns=clock()
            child.streams(sock,wake,a.deadline,refusal=False)
            a.check()
            return payload


def _settings(settings):
    cfg=dict(settings)
    require(set(cfg)==set(TIMING)|{'cancelled','parent_only_fds'} and
            all(type(cfg[k]) is int and cfg[k]==v for k,v in TIMING.items()), 'unbound sampling or cleanup settings')
    fds=cfg['parent_only_fds']
    require(type(fds) in (tuple,list) and len(fds)<=1 and all(type(fd) is int and fd>=3 for fd in fds),
            'expected at most one declared private parent lock')
    require(callable(cfg['cancelled']),'missing caller cancellation latch')
    cfg['parent_only_fds']=tuple(fds)
    return cfg


def supervise(body, *, entry_ns, deadline_ns, rss_limit, settings, validate_helper_remeasurement=False,
              product_group_recheck=False, split_write=None, readonly_collector_group_recheck=False):
    """Dedicated fresh one-shot publisher only. No late release/reuse after loss.

    Caller binds every project dispatch, the lock/inventory, closed output writers
    and durable publication. Its signal handlers and cancellation probe neither
    fork nor wait nor raise. No outside writers, ptracers, parent-changing clone,
    privilege/namespace transitions or descriptor transfers are admitted. A
    successful publisher keeps its local flag through its final callback and
    terminates; it must never fork again or be reused as a general server.
    """
    global _invoked_by
    cfg=_settings(settings)
    require(type(validate_helper_remeasurement) is bool,"Invalid helper authorization flag")
    cfg["validate_helper_remeasurement"]=validate_helper_remeasurement
    require(type(product_group_recheck) is bool and not (product_group_recheck and validate_helper_remeasurement),
            "invalid distinct PRODUCT group-recheck authority")
    cfg["product_group_recheck"]=product_group_recheck
    require(type(readonly_collector_group_recheck) is bool
            and not (readonly_collector_group_recheck and
                     (product_group_recheck or validate_helper_remeasurement or split_write is not None)),
            'mixed collector recheck authority')
    cfg['readonly_collector_group_recheck']=readonly_collector_group_recheck
    cfg['split_write']=None
    if split_write is not None:
        require(type(split_write) is dict and set(split_write)=={
            'before_sha256','before_completed_ns','before_retired_ns','cutoff_ns','lock_held'
        } and callable(split_write['lock_held']) and type(split_write['before_sha256']) is str
                and len(split_write['before_sha256'])==64
                and all(v in '0123456789abcdef' for v in split_write['before_sha256'])
                and all(type(split_write[k]) is int for k in ('before_completed_ns','before_retired_ns','cutoff_ns'))
                and 0<split_write['before_completed_ns']<=split_write['before_retired_ns']<=clock()
                <split_write['cutoff_ns']<=min(deadline_ns,split_write['before_completed_ns']+5_000_000_000)
                and not validate_helper_remeasurement and not product_group_recheck,'unbound split writer mode')
        cfg['split_write']=dict(split_write)
    require(callable(body) and type(entry_ns) is int and type(deadline_ns) is int and
            0<entry_ns<=clock() and entry_ns<deadline_ns and type(rss_limit) is int and rss_limit>0,
            'invalid original clock/budget/body')
    a=Accounting(entry_ns,deadline_ns,rss_limit,cfg); child=Custody(a); r=a.receipt
    r.update(terminal_group_recheck_enabled=(product_group_recheck or readonly_collector_group_recheck),
             terminal_group_recheck_debits=0,readonly_collector_group_recheck=readonly_collector_group_recheck)
    if split_write is not None:
        r['split_write_grants']=[]
    sock=None; wake=None
    def release(fn,*args):
        try: fn(*args)
        except BaseException as exc:
            if a.first_failure is None: raise a.latch(exc) from exc
            r['cleanup'].append('secondary: '+repr(exc)[:512])
    def close_at_handoff(fn,*args):
        def close(exc_type,primary,traceback):
            if primary is not None: _stamp_refusal(primary)
            try: fn(*args)
            except BaseException as exc:
                if primary is None:
                    _stamp_refusal(exc)
                    raise
                r['cleanup'].append('secondary: '+repr(exc)[:512])
        return close
    def tail_guard():
        a.check(); require(not _root_view(a) and _empty_wait(),'root-only membership or all-eligible wait debt')
        require(child.waited and child.peer_eof and child.wake_eof,'lost prior body/writer proof')
    with ExitStack() as stack:
        try:
            require(_invoked_by!=a.owner,'dedicated publisher already used; no retry')
            _invoked_by=a.owner
            base=a.sample('entry-root'); r['entry_to_first_sample_ns']=base['end_ns']-entry_ns
            _visibility(); _setup(a)
            cfg['tick']=entry_ns+cfg['interval_ns']
            require(a.check()<cfg['tick'],'missed fixed restricted startup tick')
            _reserve(cfg,clock(),deadline_ns)
            root_handle=os.pidfd_open(a.owner); stack.callback(release,os.close,root_handle)
            _pidfd_name(root_handle,a.owner); signal.pidfd_send_signal(root_handle,0)
            sock,peer=socket.socketpair(socket.AF_UNIX,socket.SOCK_SEQPACKET)
            stack.callback(release,sock.close)
            with ExitStack() as handoff:
                handoff.push(close_at_handoff(peer.close))
                sock.setblocking(False); peer.setblocking(False)
                wake,write=os.pipe2(os.O_CLOEXEC|os.O_NONBLOCK)
                handoff.push(close_at_handoff(os.close,write))
                stack.callback(release,os.close,wake)
                memory=mmap.mmap(-1,PAGESIZE); stack.callback(release,memory.close); cfg['memory']=memory
                cfg['child_fds']={fd:_fd_identity(fd) for fd in (root_handle,peer.fileno(),write)}
                base_fds={0,1,2,*cfg['parent_only_fds']}
                require(_open_fds()==base_fds|{root_handle,peer.fileno(),sock.fileno(),wake,write},
                        'unexpected pre-fork descriptor')
                _prctl(cfg['lib'],36,1); child.set_here=True
                require(not _root_view(a) and _empty_wait(),'subreaper readback or childless custody failed')
                r['entry_custody']['subreaper_set_ns']=clock(); a.work_active=True
                r['fork_begin_ns']=a.check(); require(r['fork_begin_ns']<cfg['tick'],'late first fork')
                child.pid=os.fork()
                if child.pid==0:
                    setup_stage=['descriptor_handoff']
                    try:
                        sock.close(); os.close(wake)
                        code=_child(body,peer,a.owner,root_handle,write,cfg,deadline_ns,cfg['lib'],setup_stage)
                    except BaseException as exc:
                        code=2
                        if setup_stage[0] is not None:
                            try:
                                errno_value=getattr(exc,'errno',None)
                                _send(peer,['error',1,dict(stage=setup_stage[0],
                                         errno=errno_value if type(errno_value) is int else None)])
                            except BaseException: pass
                    os._exit(code)
            child.handle=os.pidfd_open(child.pid); stack.callback(release,os.close,child.handle)
            proc=os.open('/proc/'+str(child.pid),DIR); stack.callback(release,os.close,proc)
            child.pin=DirectPin(child.pid,proc,child.handle)
            require(_open_fds()==base_fds|{root_handle,sock.fileno(),wake,proc,child.handle},
                    'unexpected post-fork publisher descriptor')
            payload=_monitor(a,child,sock,wake)
            a.final_guard=tail_guard
            last=a.final()
            r['custody_confirmation']=dict(subreaper_set_ns=r['entry_custody']['subreaper_set_ns'],
                    fork_begin_ns=r['fork_begin_ns'],body_pid=child.pid,body_wait_ns=r['body_wait4']['returned_ns'],
                    body_exitcode=r['body_wait4']['exitcode'],echild_ns=child.echild_ns,all_eligible_echild=True,
                    no_debt=True,wake_eof=child.wake_eof,peer_eof=child.peer_eof,solo_sample_ns=last['end_ns'],
                    subreaper_lifetime='through dedicated publisher exit')
        except BaseException as exc:
            primary=a.latch(exc); a.work_active=False
            if sock is not None:
                try: sock.shutdown(socket.SHUT_WR)
                except OSError as e:
                    if e.errno!=errno.ENOTCONN: release(sock.close); r['cleanup'].append('revocation: '+repr(e))
            try: child.retire(sock,wake)
            except BaseException as secondary:
                ret=r['retirement']; ret.update(status='RETIREMENT_UNCONFIRMED',quarantine=True,
                        error=str(secondary)[:512],errno=getattr(secondary,'errno',None),observation_ns=_observation_time(),
                        body_waited=child.waited,wake_eof=child.wake_eof,peer_eof=child.peer_eof)
                r['quarantine']=True; r['cleanup'].append('retirement: '+repr(secondary)[:512])
                _record_proc_read_cleanup(r, secondary)
            raise primary from exc
        finally: release(a.close_previous,False)
    try:
        require(_open_fds()==base_fds and all(_fd_identity(fd)==r['entry_custody']['fds'][str(fd)]
                for fd in base_fds),'publisher FD debt or replaced entry descriptor at handoff')
        tail_guard()
    except BaseException as exc: raise a.latch(exc) from exc
    return payload,r,a.final
