"""Qualification-only bound GitHub reader. No write transport."""
import hashlib,json,os,re,select,socket,subprocess,sys,time
from contextlib import ExitStack
from pathlib import Path
here=Path(__file__).resolve().parent
sys.path[:0]=[str(here),str(here.parent/'source')]
from stage2_fixture_peer import accept_one,guard_alive
from stage2_relay_channel import Server,MAX_SEQ,close_guard
from stage2_relay_contract import dispatch,require
from split_collector_native_candidate import restricted_gh
import inventory_projection as m
import portable_transport_v2 as tr

ENV={'HOME':'/home/hudson','LANG':'C.UTF-8','PATH':'/usr/bin:/bin','GH_HOST':'github.com',
     'GH_PROMPT_DISABLED':'1','GH_TELEMETRY':'false','GH_NO_UPDATE_NOTIFIER':'1','GH_PAGER':'cat','GIT_OPTIONAL_LOCKS':'0'}

def scoped(scope):
    require(os.getuid()==os.geteuid()==1000,'broker not unprivileged')
    require(Path('/proc/self/cgroup').read_text()==f'0::/system.slice/{scope}\n','wrong broker service')
    path=Path('/sys/fs/cgroup/system.slice')/scope
    require(os.statvfs(path).f_flag & os.ST_RDONLY,'broker cgroup mount is writable')

def invoke_gh(argv,*,cwd,timeout,env,check,deadline=None):
    require(cwd is None and env is None and argv[:2]==[str(tr.GH),'api'],'invalid broker invocation')
    end=time.monotonic()+timeout
    if deadline is not None: end=min(end,deadline)
    with ExitStack() as owners:
        def own(label,action,*args,**kwargs):
            def finish(_kind,primary,_traceback):
                try: action(*args,**kwargs)
                except BaseException as cleanup:
                    if primary is None: raise
                    primary.add_note('broker '+label+' failed: '+type(cleanup).__name__)
            owners.push(finish)
        fd=tr.get_pin()
        own('executable pin close',os.close,fd)
        check()
        require(time.monotonic()<end,'broker command deadline')
        p=subprocess.Popen(argv,executable=f'/proc/self/fd/{fd}',pass_fds=(fd,),env=ENV,
                           stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        own('stderr close',p.stderr.close)
        own('stdout close',p.stdout.close)
        def retire():
            if p.poll() is None:
                p.kill()
        own('reap',p.wait,timeout=.5)
        own('kill',retire)
        return tr.bounded(p,end,m.MAX_JSON,check)

def ledger_entry(argv,result):
    j=json.loads(result)
    require(isinstance(j,(dict,list)),'invalid upstream response')
    return dict(argv_sha256=m.digest(argv[2:]),response_sha256=m.digest(j),
                raw_sha256=hashlib.sha256(result.encode()).hexdigest())

def phase(stream,pin,*,end,invoke=invoke_gh,shared_deadline=False,caller_owns_stream=False):
    server=Server(stream); rows=[]
    request_end=end
    def check(): guard_alive(pin,request_end)
    def run(argv,*,cwd,timeout,env,deadline=None):
        nonlocal request_end
        if shared_deadline:
            request_end=min(end,deadline)
            result=invoke(argv,cwd=cwd,timeout=timeout,env=env,check=check,deadline=request_end)
        else:
            result=invoke(argv,cwd=cwd,timeout=timeout,env=env,check=check)
        rows.append(ledger_entry(argv,result))
        return result
    while True:
        request_end=end
        remaining=end-time.monotonic()
        require(remaining>0,'live relay phase elapsed')
        rr,_,_=select.select([stream],[],[],min(remaining,.020))
        if not rr: check();continue
        if stream.recv(1,socket.MSG_PEEK)==b'':
            require(time.monotonic()<end,'live relay phase elapsed')
            break
        require(len(rows)<MAX_SEQ,'too many phase requests')
        server.handle_one(lambda raw:dispatch(raw,projection=m,restrict=restricted_gh,invoke=run,
                         remaining=lambda:min(120,max(0,end-time.monotonic())),shared_deadline=shared_deadline),
                         check=check,deadline=end,response_deadline=lambda:request_end,caller_owns_stream=caller_owns_stream)
    require(rows,'live relay received no requests')
    return rows

def expect_worker(unit):
    group=Path('/sys/fs/cgroup/system.slice')/unit/'cgroup.events'
    try:
        with group.open('rb') as f: raw=f.read(4097)
    except FileNotFoundError as exc:
        raise ValueError('worker retired before second relay phase') from exc
    require(len(raw)<=4096 and b'populated 1' in raw.splitlines(),'worker retired before second relay phase')

def publish_ledger(ledger,raw):
    tmp=ledger.with_suffix('.tmp')
    fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        f=os.fdopen(fd,'wb')
        with close_guard(f.close, 'ledger stream close'):
            if f.write(raw)!=len(raw): raise OSError('incomplete ledger write')
            f.flush()
            os.fsync(f.fileno())
        os.link(tmp,ledger,follow_symlinks=False)
    except BaseException as primary:
        try: tmp.unlink()
        except BaseException as cleanup:
            primary.add_note('ledger temporary file cleanup failed: '+type(cleanup).__name__)
        raise
    else:
        tmp.unlink()

def serve(listener,worker,scope,run_id):
    require(re.fullmatch(r"[a-f0-9]{64}",run_id) is not None,"invalid independent run identity")
    scoped(scope)
    require(listener.family==socket.AF_UNIX and listener.getsockopt(socket.SOL_SOCKET,socket.SO_ACCEPTCONN)==1,
            'no bound listener')
    end=time.monotonic()+244
    phases=[]
    for role in ('before','after'):
        if role=='before':
            stream,pin=accept_one(listener,worker,end)
        else:
            stream,pin=accept_one(listener,worker,min(end,time.monotonic()+8),alive=lambda:expect_worker(worker))
        with close_guard(lambda:os.close(pin), 'broker peer pin close'), close_guard(stream.close, 'broker stream close'):
            rows=phase(stream,pin,end=min(end,time.monotonic()+120),shared_deadline=True,caller_owns_stream=True)
        phases.append(dict(role=role,requests=rows))
    ledger=Path('/run/ogn-stage2-ledger')/('broker-'+worker+'.json')
    stat=ledger.parent.stat()
    require(stat.st_uid==1000 and stat.st_mode&0o077==0,'ledger mount not private')
    raw=json.dumps(dict(broker_phases=phases,run_id=run_id,worker_unit=worker,admission=False),separators=(',',':')).encode()
    require(0<len(raw)<=1<<20,'ledger too large')
    publish_ledger(ledger,raw)
    print(json.dumps(dict(read_counts=[len(p['requests']) for p in phases],
                         ledger_sha256=hashlib.sha256(raw).hexdigest(),admission=False)),file=sys.stderr,flush=True)

if __name__=='__main__':
    require(len(sys.argv)==4 and sys.argv[2]=='ogn-stage2-reader-'+sys.argv[1].removeprefix('omnigenis-ns-offline-'),
            'wrong broker binding')
    listener=socket.socket(fileno=os.dup(0))
    with close_guard(listener.close, 'broker listener close'): serve(listener,*sys.argv[1:])
