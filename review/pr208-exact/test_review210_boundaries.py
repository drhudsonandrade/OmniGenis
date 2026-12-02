import copy,hashlib,json,os,socket,sys,signal,subprocess,tempfile,time,types,unittest
from pathlib import Path
from unittest.mock import patch
sys.path[:0]=[str(Path(__file__).resolve().parent)]
import busy_overlap_trial as busy
import stage2_fixture_peer as peer
import namespace_proc_view as proc
import pair_namespace_relay_read as pair
import supervisor_namespace_overlap_v2 as supervisor
import verify_stage2_relay_read as verifier

class Boundaries(unittest.TestCase):
    def test_late_counter_not_read_twice(self):
        ticks=iter((0,8_000_000,9_000_000))
        counts=iter((0,2))
        data=busy.wait_for_overlap(lambda:next(counts),0,lambda:next(ticks),now=lambda:0,
                                   pause=lambda _:None,cutoff=8_000_000)
        self.assertEqual(data['observed_units'],0)
        self.assertEqual(next(counts),2)
    def test_pid_only_mount_refused(self):
        with self.assertRaisesRegex(ValueError,'restricted procfs'):
            proc.select_mount(b'42 1 0:1 / /proc rw - proc proc rw,subset=pid\n',b'42')
    def test_publisher_timeout_has_no_implicit_unbounded_wait(self):
        class Fake:
            def __init__(self):
                self.stdout=types.SimpleNamespace(close=lambda:self.closed.append('stdout'))
                self.stderr=types.SimpleNamespace(close=lambda:self.closed.append('stderr'))
                self.closed=[];self.waits=[];self.killed=False
            def communicate(self,timeout):raise subprocess.TimeoutExpired(['fixture'],timeout)
            def kill(self):self.killed=True
            def wait(self,timeout):self.waits.append(timeout);raise subprocess.TimeoutExpired(['fixture'],timeout)
        fake=Fake()
        with self.assertRaisesRegex(TimeoutError,'bounded cleanup'):pair.capture_publisher(fake,timeout=.1,reap_timeout=.2)
        self.assertEqual((fake.closed,fake.waits,fake.killed),(['stdout','stderr'],[.2],True))
    def test_snapshot_parses_the_verified_bytes(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'snap.json'
            b=b'{"original":true}'
            p.write_bytes(b); ref=dict(path=str(p),bytes=len(b),sha256=pair.sha(b))
            self.assertEqual(pair.parse_snapshot(p,ref),{'original':True})
            p.write_bytes(b'{"switched":true}')
            with self.assertRaisesRegex(RuntimeError,'parsed bytes'):pair.parse_snapshot(p,ref)
    def test_body_transition_special_only_after_done_and_same_identity(self):
        stub=types.SimpleNamespace(child=8,a=types.SimpleNamespace(owner=1,closing_body_pid=None),leaves={8},parents=set())
        before=(1,9,False);after=(1,9,True)
        with self.assertRaisesRegex(ValueError,'unstable'):supervisor.Measurement.exit_transition(stub,8,before,after)
        stub.a.closing_body_pid=8
        with self.assertRaises(supervisor.ClosingBodyExit):supervisor.Measurement.exit_transition(stub,8,before,after)
        with self.assertRaisesRegex(ValueError,'unstable'):supervisor.Measurement.exit_transition(stub,8,before,(1,10,True))
    def test_rejects_other_run_even_before_reading_any_snapshot(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(ValueError,'run identity'):
                verifier.verify(Path(d),{'run_id':'b'*64},run_id='a'*64,worker_unit='omnigenis-ns-offline-1-2.service')
class LedgerProof(unittest.TestCase):
    def test_nonce_boolean_and_exact_original_bytes(self):
        run='a'*64; unit='omnigenis-ns-offline-1-2.service'
        with tempfile.TemporaryDirectory() as d, patch.object(verifier.m,'native_identity',return_value={'test':1}):
            root=Path(d); broker=dict(run_id=run,worker_unit=unit,admission=False,broker_phases=[])
            def store(p,obj):
                raw=json.dumps(obj).encode(); p.write_bytes(raw)
                return dict(path=str(p),bytes=len(raw),sha256=hashlib.sha256(raw).hexdigest())
            endpoint='/repos/drhudsonandrade/OmniGenis/pulls/208'
            raw_a=b'{"id": 208}'; raw_b=b'{"id":208}'
            self.assertEqual(json.loads(raw_a),json.loads(raw_b))
            for i,role in enumerate(('before','after'),1):
                cap=root/('capture-'+role);cap.mkdir()
                d1=dict(endpoint=endpoint,method='GET',query=None,pagination=None,response=json.loads(raw_a),public_write=False)
                refs=[store(cap/('NATIVE_%03d.json'%j),d1) for j in (1,2)]
                snap=store(cap/'QUALIFIED_SNAPSHOT.json',dict(evidence_sha256=verifier.m.digest({'test':1}),
                    pagination_complete=True,native_transports=refs,raw_transport_sha256=[verifier.sha(raw_a)]*2))
                full=store(root/(role+'-full.json'),dict(role=role,tx=run,snapshot=snap,record=dict(custody_confirmation=dict(no_debt=True))))
                store(root/(role+'-observation.json'),dict(role=role,tx=run,worker_unit=unit,lock=[3,4],inputs={'pin':'test'},
                    started=10*i,returned=10*i+5,sha256=full['sha256'],exit=0,waited=True,lease_held=True))
                row=dict(argv_sha256=verifier.m.digest([endpoint,'--method','GET']),response_sha256=verifier.m.digest(json.loads(raw_a)),
                         raw_sha256=verifier.sha(raw_a))
                broker['broker_phases'].append(dict(role=role,requests=[row.copy(),row.copy()]))
            def check(x):return verifier.verify(root,x,run_id=run,worker_unit=unit)
            self.assertEqual(check(broker)[0],[2,2])
            fake=copy.deepcopy(broker);fake['broker_phases'][1]['requests'][0]['raw_sha256']=verifier.sha(raw_b)
            with self.assertRaisesRegex(ValueError,'relay and collector'):check(fake)
            fake=copy.deepcopy(broker);fake['run_id']='b'*64
            with self.assertRaisesRegex(ValueError,'run identity'):check(fake)
            p=root/'after-observation.json'; v=json.loads(p.read_bytes());v['waited']=1; store(p,v)
            with self.assertRaisesRegex(ValueError,'publisher evidence'):check(broker)
class SecondPhaseWait(unittest.TestCase):
    def test_missing_worker_stops_before_accept(self):
        listener=types.SimpleNamespace(settimeout=lambda _ :self.fail('attempted accept'))
        def retired():raise ValueError('worker retired')
        with self.assertRaisesRegex(ValueError,'worker retired'):
            peer.accept_one(listener,'omnigenis-ns-offline-1-2.service',time.monotonic()+1,alive=retired)
    def test_unavailable_peer_wait_is_bounded(self):
        slices=[]; checks=[]
        listener=types.SimpleNamespace(settimeout=slices.append)
        def empty(): raise socket.timeout()
        listener.accept=empty
        with self.assertRaisesRegex(ValueError,'accept deadline'):
            peer.accept_one(listener,'omnigenis-ns-offline-1-2.service',time.monotonic()+.002,alive=lambda:checks.append(1))
        self.assertTrue(slices and checks and max(slices)<.05)

if __name__=='__main__': unittest.main(verbosity=2)
