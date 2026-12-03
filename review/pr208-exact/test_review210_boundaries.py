import copy,hashlib,json,os,socket,sys,signal,subprocess,tempfile,time,types,unittest
from pathlib import Path
from unittest.mock import patch
sys.path[:0]=[str(Path(__file__).resolve().parent)]
import busy_overlap_trial as busy
import stage2_fixture_peer as peer
import stage2_relay_channel as channel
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
    def test_group_readiness_only_rebuilds_after_original_pin_is_proven_absent(self):
        leaf=310
        info=(120,900,True)
        proof={'pid':leaf,'numeric_path_absent':True}
        inode=os.stat(__file__)
        for pinned_stat_gone in (False,True):
            with self.subTest(pinned_stat_gone=pinned_stat_gone):
                ledger=dict(samples=[{'sequence':1}])
                budget=types.SimpleNamespace(previous={leaf:(11,(120,900,False))},
                    cfg=dict(product_group_recheck=False,readonly_collector_group_recheck=True),
                    terminal_group_debit=False,work_active=True,owner=100,receipt=ledger)
                observation={}
                measurement=types.SimpleNamespace(a=budget,scheduled_periodic=True,unclassified_pid=None,
                    child=120,leaves={leaf},parents=set(),owed={},known={leaf:(11,info)},obs=observation,
                    identity=lambda *_:None,check=lambda:None)
                gone=FileNotFoundError(2,'fixture pinned stat gone')
                effects=[(info,None),gone if pinned_stat_gone else (info,None)]
                watcher=types.SimpleNamespace(register=lambda *_:None,
                    poll=lambda _: [(22,supervisor.select.POLLIN)])
                measurement.changed=lambda *args: supervisor.Measurement.changed(measurement,*args)
                with patch.object(supervisor,'clock',return_value=100), \
                     patch.object(supervisor.os,'fstat',return_value=inode), \
                     patch.object(supervisor.os,'stat',return_value=inode), \
                     patch.object(supervisor.os,'pidfd_open',return_value=22), \
                     patch.object(supervisor.os,'close') as close, \
                     patch.object(supervisor,'_pidfd_name'), \
                     patch.object(supervisor,'_stat',side_effect=effects), \
                     patch.object(supervisor.select,'poll',return_value=watcher), \
                     patch.object(measurement,'departure',return_value=proof,create=True) as departure:
                    if pinned_stat_gone:
                        with self.assertRaises(supervisor.LeafTransition):
                            supervisor.Measurement.terminal_worker_recheck(measurement,leaf,11,info,1000)
                        departure.assert_called_once_with(leaf)
                        self.assertEqual(observation['transition'],proof)
                    else:
                        self.assertIsNone(supervisor.Measurement.terminal_worker_recheck(measurement,leaf,11,info,1000))
                        departure.assert_not_called()
                        self.assertNotIn('transition',observation)
                    close.assert_called_once_with(22)
                self.assertEqual(ledger['terminal_group_recheck_debits'],1)

    def test_incomplete_split_write_has_no_done_acknowledgement(self):
        with patch.object(supervisor,'_send') as send:
            for grants in ([],[{}]):
                with self.assertRaisesRegex(ValueError,'missing split write grant'):
                    supervisor._acknowledge_grant(None,3,100,done=True,policy={},record={'split_write_grants':grants})
            send.assert_not_called()
            supervisor._acknowledge_grant(None,3,100,done=True,policy={},record={'split_write_grants':[{},{}]})
            send.assert_called_once_with(None,['grant',3,100])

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
            fake=copy.deepcopy(broker);fake['worker_unit']='omnigenis-ns-offline-1-3.service'
            with self.assertRaisesRegex(ValueError,'run identity'):check(fake)
            p=root/'after-observation.json'; v=json.loads(p.read_bytes());v['waited']=1; store(p,v)
            with self.assertRaisesRegex(ValueError,'publisher evidence'):check(broker)
class SecondPhaseWait(unittest.TestCase):
    def test_missing_worker_stops_before_accept(self):
        listener=types.SimpleNamespace(settimeout=lambda _ :self.fail('attempted accept'))
        def retired():raise ValueError('worker retired')
        with self.assertRaisesRegex(ValueError,'worker retired'):
            peer.accept_one(listener,'omnigenis-ns-offline-1-2.service',time.monotonic()+1,alive=retired)
    def test_cutoff_during_accept_or_identity_validation_closes_owned_handles(self):
        unit='omnigenis-ns-offline-1-2.service'
        for terminal_times,expected_validate,expired in (
            ((0.0,1.0),False,True),
            ((0.0,.5,1.0),True,True),
            ((0.0,.25,.5),True,False),
        ):
            with self.subTest(times=terminal_times):
                closed=[]
                stream=types.SimpleNamespace(close=lambda:closed.append('stream'))
                listener=types.SimpleNamespace(settimeout=lambda _:None,accept=lambda:(stream,None))
                with patch.object(peer.time,'monotonic',side_effect=terminal_times), \
                     patch.object(peer,'check_peer',return_value=21) as check, \
                     patch.object(peer.os,'close',side_effect=lambda fd:closed.append(fd)):
                    if expired:
                        with self.assertRaisesRegex(ValueError,'relay accept deadline'):
                            peer.accept_one(listener,unit,1.0)
                        self.assertEqual(closed,[21,'stream'] if expected_validate else ['stream'])
                    else:
                        self.assertEqual(peer.accept_one(listener,unit,1.0),(stream,21))
                        self.assertEqual(closed,[])
                    self.assertEqual(check.call_count,int(expected_validate))

    def test_unavailable_peer_wait_is_bounded(self):
        slices=[]; checks=[]
        listener=types.SimpleNamespace(settimeout=slices.append)
        def empty(): raise socket.timeout()
        listener.accept=empty
        with patch.object(peer.time,'monotonic',side_effect=[0.0,.02,.08,.1]):
            with self.assertRaisesRegex(ValueError,'accept deadline'):
                peer.accept_one(listener,'omnigenis-ns-offline-1-2.service',.1,alive=lambda:checks.append(1))
        self.assertEqual(len(checks),3)
        self.assertEqual(slices[:2],[.05,.05])
        self.assertAlmostEqual(slices[2],.02)

    def test_ready_socket_cannot_do_io_after_deadline(self):
        for receiving in (False,True):
            with self.subTest(receiving=receiving):
                def late_io(_): self.fail('late socket I/O')
                sock=types.SimpleNamespace(send=late_io,recv_into=late_io)
                with patch.object(channel.select,'select',return_value=([sock],[],[]) if receiving else ([],[sock],[])), \
                     patch.object(channel.time,'monotonic',side_effect=[0.0,1.0]):
                    with self.assertRaisesRegex(TimeoutError,'relay deadline'):
                        channel._exchange(sock,memoryview(bytearray(1)),receiving=receiving,deadline=1.0,check=lambda:None)

if __name__=='__main__': unittest.main(verbosity=2)
