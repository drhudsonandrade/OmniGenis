"""Verify native paired evidence against broker's private ordered ledger."""
import hashlib,json,re,sys
from pathlib import Path
import inventory_projection as m
HEX=re.compile(r'[0-9a-f]{64}')
def need(ok,msg):
    if not ok: raise ValueError(msg)
def sha(b): return hashlib.sha256(b).hexdigest()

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

def verify(root,broker):
    need(not list(root.glob('refusal*.json')) and broker.get('admission') is False,'refused or not read-only')
    phases=broker['broker_phases']
    need([p['role'] for p in phases]==['before','after'],'relay phases differ')
    snapshots=[]; old=None; counts=[]
    for phase in phases:
        role=phase['role']
        raw=(root/(role+'-full.json')).read_bytes()
        d=json.loads(raw); o=json.loads((root/(role+'-observation.json')).read_text())
        need(o['sha256']==sha(raw) and o['role']==d['role']==role and o['tx']==d['tx'] and
             o['exit']==0 and o['waited'] and o['lease_held'] and d['record']['custody_confirmation']['no_debt'] is True,
             'invalid publisher evidence')
        if old:
            need(all(old[k]==o[k] for k in ('tx','lock','inputs')) and old['returned']<o['started'],'broken pairing')
        old=o
        capture=root/('capture-'+role)
        snapraw=(capture/'NATIVE_SNAPSHOT.json').read_bytes()
        need(d['snapshot']['sha256']==sha(snapraw) and d['snapshot']['bytes']==len(snapraw),'snapshot not bound')
        snap=json.loads(snapraw)
        need(snap['pagination_complete'] is True and m.digest(m.native_identity(snap))==snap['evidence_sha256'],'invalid native snapshot')
        snapshots.append(snap['evidence_sha256'])
        refs=snap['native_transports']; rows=phase['requests']
        need(1<len(refs)==len(rows)<=256,'request count differs')
        for i,(ref,row) in enumerate(zip(refs,rows),1):
            name='NATIVE_%03d.json'%i
            payload=(capture/name).read_bytes()
            need(Path(ref['path']).name==name and ref['bytes']==len(payload) and ref['sha256']==sha(payload),'transport bytes differ')
            doc=json.loads(payload)
            need(doc['public_write'] is False and row['argv_sha256']==m.digest(api_args(doc)) and
                 row['response_sha256']==m.digest(doc['response']) and HEX.fullmatch(row['raw_sha256']),
                 'relay and collector evidence differs')
        counts.append(len(rows))
    need(snapshots[0]==snapshots[1],'state changed between phases')
    return counts,snapshots[0]

if __name__=='__main__':
    need(len(sys.argv)==3,'wrong argument count')
    count,identity=verify(Path(sys.argv[1]),json.loads(Path(sys.argv[2]).read_bytes()))
    print(json.dumps(dict(reads=count,identity=identity,admission=False)))
