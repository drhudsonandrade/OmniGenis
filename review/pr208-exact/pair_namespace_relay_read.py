"""Disposable paired-read qualification; no canonical lock, writer or admission."""
import ctypes,hashlib,json,os,re,resource,signal,subprocess,sys,time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

BOOT=time.monotonic_ns()
HERE=Path(__file__).resolve().parent
SRC=HERE.parent/'source'
sys.path[:0]=[str(HERE),str(SRC)]
import inventory_projection as inv
import portable_transport_v2 as tr
import supervisor_namespace_overlap_v2 as s
import namespace_boundary as ns
from stage2_relay_contract import READER_CUTOFF_NS,paired_scratch_name
from stage2_postgrant_relay_v2 import PostGrantRelay,connect_unix
from stage2_relay_channel import close_guard
import headroom_diagnostic
import busy_overlap_trial
from reader_evidence_binding import verify
from split_phase_lock import Lease,adopt
from split_collector_native_candidate import restricted_gh

WALL=120_000_000_000
MEM=512<<20
ENV={'LANG':'C.UTF-8','PATH':'/usr/bin:/bin'}
PHASES=('before','after')
OUT=Path('/run/ogn-stage2-output')

def need(ok,why):
    if not ok: raise RuntimeError(why)

def sha(b):return hashlib.sha256(b).hexdigest()
def jsonbytes(data):return json.dumps(data,allow_nan=False,separators=(',',':')).encode()

def source_identity():
    names={'reader':Path(__file__),'supervisor':HERE/'supervisor_namespace_overlap_v2.py',
           'config':HERE/'path-scope.json','base_replay':SRC/'reader_base_replay.py',
           'group_replay':SRC/'verify_reader_recheck_candidate.py'}
    return {k:sha(f.read_bytes()) for k,f in names.items()}

def reserve(root,unit):
    need(root==OUT/paired_scratch_name(unit) and root.resolve()==root
         and root.is_dir() and root.stat().st_uid==os.geteuid()
         and root.stat().st_mode&0o077==0,'not a private scratch directory')

def reader(unit,root,role,tx,shared,owner,nsdev,nsino,cgroup):
    root=Path(root)
    reserve(root,unit)
    need(role in PHASES,'invalid phase')
    ns.arm(nsdev,nsino,cgroup)
    need(not os.access('/home/hudson',os.X_OK) and not os.access('/run/user/1000',os.X_OK), 'worker home became visible')
    need(not any(k in os.environ for k in ('GH_TOKEN','GITHUB_TOKEN','SSH_AUTH_SOCK')), 'worker inherited credentials')
    need(os.statvfs(HERE).f_flag&os.ST_RDONLY,'source mount is not read-only')
    shared,owner=int(shared),int(owner)
    held=adopt(shared,root/'coordinator.lock',owner)
    need(held(),'scratch lock not held')
    deadline=BOOT+WALL
    halted=[]
    for sig in s.CANCEL_SIGNALS:
        signal.signal(sig,lambda sig,frame:halted.append(sig) if not halted else None)
    signal.signal(signal.SIGCHLD,signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK,s.CANCEL_SIGNALS)
    os.sched_setaffinity(0,{min(os.sched_getaffinity(0))})
    resource.setrlimit(resource.RLIMIT_AS,(2<<30,2<<30))
    inv.TASK=root
    inv.PATH_SCOPE=HERE/'path-scope.json'
    args=SimpleNamespace(pr=208,head='d11d64f9fbdaa7ad4836f454bccdaeb4561e1593')
    a=json.loads(inv.PATH_SCOPE.read_bytes())
    out=root/('capture-'+role)
    def collect(limit):
        ns.boundary((int(nsdev),int(nsino)),cgroup)
        tag=unit.removeprefix('omnigenis-ns-offline-').removesuffix('.service')
        endpoint='/run/ogn-stage2-relay-'+tag+'/bridge.sock'
        def connect(**kw):
            return connect_unix(endpoint,expected_uid=1000,listener_uid=0,**kw)
        relay=PostGrantRelay(connect,gh=inv.GH,admit=limit,check=limit.check_alive,
                            deadline=(deadline-s.TIMING['reap_ns'])/1e9,shared_deadline=True)
        with close_guard(relay.close, 'reader relay close'):
            raw_digests=[]
            def capture(*a,**kw):
                received=relay(*a,**kw)
                raw_digests.append(sha(received.encode('utf-8')))
                need(len(raw_digests)<=256,'too many transport responses')
                return received
            tr.integrate(inv,restricted_gh,capture)
            path=inv.output_dir(out)
            snap=inv.collect(args,a,path)
            need(snap['pagination_complete'] is True and
                 len(raw_digests)==len(snap['native_transports']),'pagination or raw response incomplete')
            snap['raw_transport_sha256']=raw_digests
            limit.check_alive()
            return inv.save(path/'QUALIFIED_SNAPSHOT.json',snap)
    original=s.Measurement.exit_transition
    def annotated(scan,pid,before,after):
        try: return original(scan,pid,before,after)
        except ValueError:
            scan.obs['refused_relation']=dict(owner=pid==scan.a.owner,body=pid==scan.child,
                was_leaf=pid in scan.leaves,known_parent=pid in scan.parents,
                same_parent=before[0]==after[0],same_start=before[1]==after[1],
                before_exited=before[2],after_exited=after[2])
            raise
    s.Measurement.exit_transition=annotated
    entry=time.monotonic_ns()
    signal.setitimer(signal.ITIMER_REAL,max(.000001,(deadline-entry)/1e9))
    try:
        snapshot,record,tail=s.supervise(collect,entry_ns=entry,deadline_ns=deadline,rss_limit=MEM,
             settings=dict(s.TIMING,parent_only_fds=(shared,),cancelled=lambda:halted[0] if halted else None),
             readonly_collector_group_recheck=True)
        tail()
        need(held() and record['custody_confirmation']['no_debt'] is True,'lost scratch custody')
        raw=jsonbytes(dict(role=role,tx=tx,boot=BOOT,entry=entry,deadline=deadline,snapshot=snapshot,record=record))
        need(0<len(raw)<=16<<20,'unexpected evidence size')
        sys.stdout.buffer.write(raw);sys.stdout.buffer.flush()
        tail()
    except s.SupervisionError as exc:
        r=exc.receipt
        retirement=r.get('retirement') or {}
        scan=r.get('incomplete_scan') or {}
        last=(scan.get('attempts') or [{}])[-1]
        wait=r.get('body_wait4') or {}
        times={k:r[k] for k in ('entry_ns','fork_begin_ns') if type(r.get(k)) is int}
        times['refusal_ns']=time.monotonic_ns()
        times['fixed_startup_tick_ns']=entry+s.TIMING['interval_ns']
        details=dict(startup_timing=times,overlap_wait=(r.get('headroom_attempt') or {}).get('overlap_wait'),headroom=(r.get('headroom_attempt') or {}).get('decisive_observation'),scan_label=scan.get('label'),scan_stage=last.get('stage'),
                     relation=last.get('refused_relation'),body_exit=wait.get('exitcode'),
                     entered_callback=out.exists(),refusal=str(exc)[:250],retirement={k:retirement.get(k) for k in
                     ('status','all_eligible_echild','peer_eof','wake_eof')},admission=False)
        print(json.dumps(details),file=sys.stderr,flush=True)
        raise SystemExit(71)
    finally:
        signal.setitimer(signal.ITIMER_REAL,0)
        os.close(shared)

def checkpoint(p,raw):
    primary=None
    try:
        with p.open('xb') as f:
            try:
                if f.write(raw)!=len(raw): raise OSError('incomplete checkpoint write')
                f.flush();os.fsync(f.fileno())
            except BaseException as exc:
                primary=exc
                raise
    except BaseException as exc:
        if primary is None or exc is primary: raise
        primary.add_note('checkpoint stream close failed: '+type(exc).__name__)
    if primary is not None:
        raise primary

def publish_phase(root,role,raw,observation):
    report=root/(role+'-full.json')
    observed=root/(role+'-observation.json')
    pending_report=report.with_suffix('.pending')
    pending_observed=observed.with_suffix('.pending')
    checkpoint(pending_report,raw)
    checkpoint(pending_observed,jsonbytes(observation))
    os.link(pending_report,report)
    pending_report.unlink()
    # The observer owns this fresh directory. Both files have been synced and
    # closed; linking the observation commits the pair without replacing a file.
    os.link(pending_observed,observed)
    try: pending_observed.unlink()
    except OSError as cleanup:
        print('committed observation staging cleanup failed: '+type(cleanup).__name__,file=sys.stderr)

def refuse(path,message,raw,*,cause=None,cleanup=()):
    refusal=RuntimeError(message)
    for note in cleanup:
        refusal.add_note(note)
    # An interrupted write may leave this private staging file in a retired attempt.
    # The final name appears only after writing, syncing and closing the complete receipt.
    pending=path.with_suffix('.pending')
    try:
        checkpoint(pending,raw)
        os.link(pending,path)
    except OSError as storage:
        refusal.add_note('refusal checkpoint failed: '+type(storage).__name__)
        for note in getattr(storage,'__notes__',()):
            refusal.add_note(note)
    else:
        try: pending.unlink()
        except OSError as storage:
            refusal.add_note('refusal staging cleanup failed: '+type(storage).__name__)
    raise refusal from cause

def refuse_caused(path,message,detail,cause):
    cleanup=getattr(cause,'__notes__',())
    if cleanup: detail['cleanup']=cleanup
    refuse(path,message,jsonbytes(detail),cause=cause,cleanup=cleanup)

def refusal_bytes(role,code,observer_echild,err):
    fail=dict(role=role,exit=code,observer_echild=observer_echild,admission=False)
    if code==71:
        # A reader emits one small JSON diagnostic. Keep unexpected stderr private.
        limit=64<<10
        line=err[:limit+1].partition(b'\n')[0]
        if 0<len(line)<=limit:
            try:
                detail=json.loads(line.decode('utf-8'))
                fields={'startup_timing','overlap_wait','headroom','scan_label','scan_stage','relation',
                        'body_exit','entered_callback','refusal','retirement','admission'}
                if (type(detail) is dict and detail.keys()==fields and detail['admission'] is False
                        and type(detail['refusal']) is str and len(detail['refusal'])<=250):
                    return jsonbytes(dict(fail,inner=detail))
            except (ValueError,RecursionError):
                pass
        fail['inner_unparsed_sha256']=sha(err)
    return jsonbytes(fail)

def no_children():
    try:
        os.waitid(os.P_ALL,0,os.WEXITED|os.WNOHANG|os.WNOWAIT|0x40000000)
    except ChildProcessError:
        return True
    return False

def publisher_pipe(stream,name):
    return close_guard(stream.close,'publisher '+name+' close')

@contextmanager
def defer_launch_sigint():
    # The observer is single-threaded. Keep SIGINT pending until the reader's
    # pipes and bounded retirement handler are owned. The reader installs its
    # own cancellation handlers before unblocking SIGINT.
    previous=signal.pthread_sigmask(signal.SIG_BLOCK,{signal.SIGINT})
    deferred=True
    def restore():
        nonlocal deferred
        if deferred:
            deferred=False
            signal.pthread_sigmask(signal.SIG_SETMASK,previous)
    try:
        yield restore
    finally:
        restore()

def capture_publisher(p, *, timeout=122, reap_timeout=1, deadline_ns=None, restore_signals=None):
    # Popen.__exit__ could wait past both deadlines. Retire explicitly on timeout.
    with publisher_pipe(p.stderr,'stderr'), publisher_pipe(p.stdout,'stdout'):
        try:
            if restore_signals is not None:
                restore_signals()
            if deadline_ns is not None:
                timeout=min(timeout,(deadline_ns-time.monotonic_ns())/1e9)
                if timeout<=0: raise subprocess.TimeoutExpired('publisher',0)
            output=p.communicate(timeout=timeout)
            if deadline_ns is not None and time.monotonic_ns()>=deadline_ns:
                raise subprocess.TimeoutExpired('publisher',timeout)
            return output
        except BaseException as primary:
            if isinstance(primary,KeyboardInterrupt) and p.returncode is not None:
                # communicate() may already have waited before SIGINT arrived.
                raise
            cleanup=[]
            try: p.kill()
            except ProcessLookupError: pass
            except BaseException as exc: cleanup.append('publisher kill failed: '+type(exc).__name__)
            try: p.wait(timeout=reap_timeout)
            except BaseException as exc:
                retired=False
                cleanup.append('publisher reap failed: '+type(exc).__name__)
            else:
                retired=True
            if isinstance(primary,subprocess.TimeoutExpired):
                message=('publisher timeout; retired direct child, no reuse' if retired
                         else 'publisher did not retire within bounded cleanup')
                failure=TimeoutError(message)
                for note in cleanup: failure.add_note(note)
                raise failure from primary
            for note in cleanup: primary.add_note(note)
            raise

def parse_snapshot(path,ref):
    need(ref['path']==str(path),'snapshot path not bound')
    with path.open('rb') as stream:
        value=stream.read((16<<20)+1)
    need(len(value)<=16<<20 and ref['bytes']==len(value) and ref['sha256']==sha(value),
         'snapshot parsed bytes differ from receipt')
    return json.loads(value)

def pair(unit,root,approved,host_namespace,host_pid,run_id):
    need(re.fullmatch(r'[a-f0-9]{64}',run_id) is not None,'invalid independent run identity')
    root=Path(root)
    ids,cgroup=ns.anchor(host_namespace,host_pid)
    need(cgroup.endswith('/'+unit),'wrong offline unit binding')
    need(root==OUT/paired_scratch_name(unit) and not root.exists(),
         'invalid fresh scratch directory')
    root.mkdir(mode=0o700)
    reserve(root,unit)
    manifest=(HERE/'NS_PAIRED_READ_ONLY.sha256').read_bytes()
    need(sha(manifest)==approved,'pair input manifest drift')
    for line in manifest.decode('utf-8').splitlines():
        digest,name=line.split('  ')
        p=HERE/name
        need(p.resolve() in {*(HERE/x for x in ('pair_namespace_relay_read.py','stage2_postgrant_relay_v2.py','stage2_relay_channel.py','stage2_relay_contract.py','namespace_boundary.py','namespace_proc_view.py','headroom_diagnostic.py','busy_overlap_trial.py','supervisor_namespace_overlap_v2.py','run_bound_inventory.py',
                         'inventory_projection.py','path-scope.json','portable_transport_v2.py')),
                         *(SRC/x for x in ('supervisor_readonly_recheck_candidate.py','reader_evidence_binding.py',
                         'reader_base_replay.py','verify_reader_recheck_candidate.py','split_phase_lock.py',
                         'split_collector_native_candidate.py','split_transport_contract.py'))}
             and sha(p.read_bytes())==digest,'pair source changed')
    need(no_children() and len(os.listdir('/proc/self/task'))==1,'pair observer not solitary')
    if signal.getsignal(signal.SIGCHLD)!=signal.SIG_DFL:
        message='pair observer requires default SIGCHLD to collect reader status'
        refuse(root/'refusal-before.json',message,jsonbytes(dict(role='before',refusal=message,admission=False)))
    libc=ctypes.CDLL(None,use_errno=True)
    need(libc.prctl(36,1,0,0,0)==0,'cannot observe adopted children')
    pins=source_identity()
    tx=run_id
    lock=root/'coordinator.lock'
    lock.touch(mode=0o600,exist_ok=False)
    result=[]
    with Lease(lock) as lease:
        inode=os.fstat(lease.fd)
        tag=[inode.st_dev,inode.st_ino]
        for role in PHASES:
            refusal_path=root/('refusal-'+role+'.json')
            try:
                try:
                    need(no_children(),'observer has unreconciled children')
                    need(lease.held(),'observer lost scratch custody')
                    need(pins==source_identity(),'observer source drift')
                except RuntimeError as exc:
                    refuse_caused(refusal_path,'phase preflight refused; no next phase',
                                  dict(role=role,refusal=str(exc),admission=False),exc)
                started=time.monotonic_ns()
                cutoff=started+READER_CUTOFF_NS
                cmd=['/usr/bin/python3','-I','-B',str(Path(__file__).resolve()),'reader',unit,str(root),
                     role,tx,str(lease.fd),str(lease.owner),str(ids[0]),str(ids[1]),cgroup]
                with defer_launch_sigint() as restore_signals:
                    p=subprocess.Popen(cmd,env=ENV,pass_fds=(lease.fd,),stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE,stderr=subprocess.PIPE)
                    try:
                        raw,err=capture_publisher(p,deadline_ns=cutoff,restore_signals=restore_signals)
                        returned=time.monotonic_ns()
                        if returned>=cutoff:
                            raise TimeoutError('publisher observation reached cutoff after capture')
                    except TimeoutError as exc:
                        refuse_caused(refusal_path,'publisher timed out; no next phase',
                                      dict(refusal=str(exc),admission=False),exc)
                pid=p.pid
                code=p.returncode
                observer_echild=no_children()
                if code or err or not observer_echild:
                    refuse(refusal_path,'reader refused; no next phase',refusal_bytes(role,code,observer_echild,err))
                obs=dict(role=role,tx=tx,worker_unit=unit,lock=tag,inputs=source_identity(),started=started,returned=returned,
                         waited=True,exit=code,pid=pid,lease_held=lease.held(),sha256=sha(raw))
                exp=dict(role=role,tx=tx,lock=tag,inputs=pins,cutoff=cutoff,
                         wall_ns=WALL,clock_origin='boot')
                try:
                    bound=verify(raw,obs,exp,cfg=s.TIMING,page=os.sysconf('SC_PAGE_SIZE'),budget=MEM)
                    report=json.loads(raw)
                    need(tuple(report['record']['entry_custody']['pid_ns'])==ids and
                         ns.boundary(ids,cgroup)==ids,'receipt namespace differs from observer')
                    ref=bound['snapshot']; expected_path=root/('capture-'+role)/'QUALIFIED_SNAPSHOT.json'
                    snap=parse_snapshot(expected_path,ref)
                    identity=snap['evidence_sha256']
                    need(snap['pagination_complete'] is True and len(snap['native_transports'])>1
                         and inv.digest(inv.native_identity(snap))==identity,'native completeness or identity differs')
                    if result:
                        need(result[0]['state']==identity,'GitHub changed between phases')
                except Exception as exc:
                    refuse_caused(refusal_path,'verification refused; no next phase',
                                  dict(refusal=str(exc)[:250],admission=False),exc)
                publish_phase(root,role,raw,obs)
                result.append(dict(role=role,read_count=len(snap['native_transports']),state=identity,
                                   stdout_sha256=sha(raw),outer_echild=True,admission=False))
            except OSError as exc:
                detail=dict(role=role,refusal='phase I/O failed',exception_type=type(exc).__name__,
                            errno=exc.errno,admission=False)
                refuse_caused(refusal_path,f'phase I/O failed ({type(exc).__name__}, errno {exc.errno}); no next phase',
                              detail,exc)
    print(json.dumps(dict(phases=result,scope='isolated_read_only_candidate',admission=False)),flush=True)

if __name__=='__main__':
    try:
        if len(sys.argv)==8 and sys.argv[1]=='pair': pair(*sys.argv[2:])
        elif len(sys.argv)==11 and sys.argv[1]=='reader': reader(*sys.argv[2:])
        else: raise RuntimeError('unsupported qualification entry')
    except RuntimeError as e:
        print(str(e),*getattr(e,'__notes__',()),sep='\n',file=sys.stderr)
        raise SystemExit(72)
