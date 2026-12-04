"""Verify native paired evidence against broker's private ordered ledger."""
import hashlib,json,re,sys
from pathlib import Path
import inventory_projection as m
from stage2_relay_contract import READER_CUTOFF_NS,paired_scratch_name
HEX=re.compile(r'[0-9a-f]{64}')
SOURCE_KEYS=frozenset(('reader','supervisor','config','base_replay','group_replay'))
READER_WALL_NS=120_000_000_000
def need(ok,msg):
    if not ok: raise ValueError(msg)
def sha(b): return hashlib.sha256(b).hexdigest()

def paired_pid_namespace(entry_custody,previous):
    identity=entry_custody.get('pid_ns') if isinstance(entry_custody,dict) else None
    need(isinstance(identity,list) and len(identity)==2 and all(type(n) is int for n in identity)
         and identity[0]>=0 and identity[1]>0,'invalid PID namespace identity')
    need(previous is None or identity==previous,'PID namespace differs between phases')
    return identity

def read_bound_json(path, ref, *, size_error, content_error):
    declared = ref.get('bytes')
    need(type(declared) is int and 0 < declared <= m.MAX_JSON, size_error)
    with path.open('rb') as stream:
        payload = stream.read(declared + 1)
    need(len(payload) == declared and sha(payload) == ref['sha256'], content_error)
    return json.loads(payload)

def read_native(capture,producer_capture,i,ref):
    name=f'NATIVE_{i:03d}.json'
    need(ref['path']==str(producer_capture/name),'invalid native receipt path')
    return read_bound_json(capture/name,ref,size_error='invalid transport bytes',content_error='transport bytes differ')

def api_args(row):
    if row['method']=='READ_GRAPHQL':
        q=row['query']
        need(q in (m.THREAD_QUERY,m.COMMENT_QUERY),'unbounded GraphQL result')
        args=['graphql','-f','query='+q]
        fields=row['fields']
        order=('number','cursor') if q==m.THREAD_QUERY else ('id','cursor')
        for k in order:
            if k in fields: args += ['-F' if type(fields[k]) is int else '-f',k+'='+str(fields[k])]
        return args
    need(row['method']=='GET' and row['query'] is None,'unexpected native method')
    args=[row['endpoint'],'--method','GET']
    if row['pagination'] is not None: args+=['--paginate','--slurp']
    return args

def verify(root,broker,*,run_id,worker_unit):
    need(HEX.fullmatch(run_id) is not None
         and broker.get('run_id')==run_id and broker.get('worker_unit')==worker_unit,'broker run identity differs')
    need(not list(root.glob('refusal*.json')) and broker.get('admission') is False,'refused or not read-only')
    producer_root=Path('/run/ogn-stage2-output')/paired_scratch_name(worker_unit)
    phases=broker['broker_phases']
    need([p['role'] for p in phases]==['before','after'],'relay phases differ')
    snapshots=[]; old=None; counts=[]
    pid_namespace=None
    for phase in phases:
        role=phase['role']
        raw=(root/(role+'-full.json')).read_bytes()
        d=json.loads(raw); o=json.loads((root/(role+'-observation.json')).read_text())
        need(o['sha256']==sha(raw) and o['role']==d['role']==role and o['tx']==d['tx']==run_id and o.get('worker_unit')==worker_unit and
             type(o['exit']) is int and o['exit']==0 and o['waited'] is True and o['lease_held'] is True and d['record']['custody_confirmation']['no_debt'] is True,
             'invalid publisher evidence')
        pid_namespace=paired_pid_namespace(d['record'].get('entry_custody'),pid_namespace)
        started,returned=o.get('started'),o.get('returned')
        boot,entry,deadline=d.get('boot'),d.get('entry'),d.get('deadline')
        need(all(type(stamp) is int for stamp in (started,boot,entry,returned,deadline))
             and 0 < started <= boot <= entry < returned < deadline <= started+READER_CUTOFF_NS
             and deadline-boot==READER_WALL_NS, 'invalid observation interval')
        record_entry=d['record'].get('entry_ns')
        record_deadline=d['record'].get('deadline_ns')
        need(type(record_entry) is int and record_entry==entry
             and type(record_deadline) is int and record_deadline==deadline,
             'supervisor clocks differ from publisher')
        inputs=o.get('inputs')
        need(isinstance(inputs,dict) and inputs.keys()==SOURCE_KEYS
             and all(isinstance(value,str) and HEX.fullmatch(value) for value in inputs.values()),
             'invalid source identity')
        lock=o.get('lock')
        need(isinstance(lock,list) and len(lock)==2 and all(type(n) is int and n>=0 for n in lock),
             'invalid lock identity')
        if old:
            need(all(old[k]==o[k] for k in ('tx','lock','inputs')) and old['returned']<o['started'],'broken pairing')
        old=o
        capture=root/('capture-'+role)
        producer_capture=producer_root/('capture-'+role)
        snapshot_name='QUALIFIED_SNAPSHOT.json'
        expected_path=producer_capture/snapshot_name
        need(d['snapshot'].get('path')==str(expected_path),'invalid snapshot receipt path')
        snap=read_bound_json(capture/snapshot_name,d['snapshot'],size_error='invalid snapshot size',
                             content_error='snapshot not bound')
        need(snap['pagination_complete'] is True and m.digest(m.native_identity(snap))==snap['evidence_sha256'],'invalid native snapshot')
        snapshots.append(snap['evidence_sha256'])
        refs=snap['native_transports']; rows=phase['requests']; raw_digests=snap['raw_transport_sha256']
        need(type(raw_digests) is list and 1<len(refs)==len(rows)==len(raw_digests)<=256,'request count differs')
        for i,(ref,row,raw_digest) in enumerate(zip(refs,rows,raw_digests),1):
            doc=read_native(capture,producer_capture,i,ref)
            need(doc['public_write'] is False and row['argv_sha256']==m.digest(api_args(doc)) and
                 row['response_sha256']==m.digest(doc['response']) and HEX.fullmatch(raw_digest) is not None and row['raw_sha256']==raw_digest,
                 'relay and collector evidence differs')
        counts.append(len(rows))
    need(snapshots[0]==snapshots[1],'state changed between phases')
    return counts,snapshots[0]

if __name__=='__main__':
    need(len(sys.argv)==5,'wrong argument count')
    count,identity=verify(Path(sys.argv[1]),json.loads(Path(sys.argv[2]).read_bytes()),run_id=sys.argv[3],worker_unit=sys.argv[4])
    print(json.dumps(dict(reads=count,identity=identity,admission=False)))
