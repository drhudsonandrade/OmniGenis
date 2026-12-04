import copy,hashlib,json,os,socket,sys,signal,subprocess,tempfile,time,types,unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
sys.path[:0]=[str(Path(__file__).resolve().parent)]
import busy_overlap_trial as busy
import stage2_fixture_peer as peer
import stage2_pair_read_broker_v2 as read_broker
import stage2_relay_channel as channel
import namespace_proc_view as proc
import pair_namespace_relay_read as pair
import supervisor_namespace_overlap_v2 as supervisor
import verify_stage2_relay_read as verifier

class Boundaries(unittest.TestCase):
    def test_busy_census_probes_use_original_transfer_cutoff(self):
        for label,after_open,cancel in (('busy-admission',199,False),('busy-admission',200,False),
                                       ('busy-admission',201,False),('busy-admission',201,True),('periodic',201,False)):
            with self.subTest(label=label,after_open=after_open,cancel=cancel),supervisor.ExitStack() as stack:
                now,pending=190,None
                a=supervisor.Accounting(150,1000,8*supervisor.PAGESIZE,dict(tick=100,interval_ns=100,
                    max_scan_ns=150,max_gap_ns=300,cancelled=lambda:pending))
                pid=a.owner+1
                info=(a.owner,11,False)
                a.previous={pid:(41,info)}
                a.receipt.update(fork_begin_ns=80,headroom_attempt=dict(bootstrap_begin_ns=80,tick_ns=100))
                a.progress=bytearray(16)
                supervisor.ctypes.c_uint64.from_buffer(a.progress).value=1
                supervisor.ctypes.c_uint64.from_buffer(a.progress,8).value=95
                fields=['S']+['0']*21
                fields[1],fields[19],fields[21]=str(a.owner),'11','1'
                raw=(f'{pid} (fixture) '+' '.join(fields)).encode()
                def run(scan,obs,closing):
                    scan.obs=obs
                    scan.read_rows({pid:info})
                    return {pid:info}
                def open_stat(path,flags,*,dir_fd):
                    nonlocal now,pending
                    self.assertEqual((path,dir_fd),('stat',41))
                    now=after_open
                    if cancel: pending=signal.SIGTERM
                    return 51
                stack.enter_context(patch.object(supervisor.Measurement,'run',run))
                stack.enter_context(patch.object(supervisor,'clock',side_effect=lambda:now))
                stack.enter_context(patch.object(os,'open',side_effect=open_stat))
                reads=stack.enter_context(patch.object(os,'read',side_effect=[raw,b'']))
                closes=stack.enter_context(patch.object(os,'close'))
                dup=stack.enter_context(patch.object(os,'dup',return_value=61))
                if label=='busy-admission' and after_open>=200:
                    reason='parent cancellation' if cancel else 'busy census reached transfer cutoff'
                    with self.assertRaisesRegex(ValueError,reason): a.sample(label,pid,closing=True)
                    reads.assert_not_called(); dup.assert_not_called()
                    closes.assert_called_once_with(51)
                    self.assertEqual((a.previous,a.receipt['samples']),({pid:(41,info)},[]))
                else:
                    sample=a.sample(label,pid,closing=label=='busy-admission')
                    self.assertTrue(sample['complete'])
                    self.assertEqual((sample['start_ns'],sample['end_ns']),(190,after_open))
                    self.assertEqual(reads.call_count,2)
                    self.assertEqual(a.previous,{pid:(61,info)})

    def test_adoptee_wait_receipt_survives_return_clock_failure(self):
        for outcome in ('timely','clock failure','late'):
            with self.subTest(outcome=outcome),supervisor.ExitStack() as stack:
                a=supervisor.Accounting(10,1000,8192,dict(interval_ns=20,grace_ns=10,reap_ns=40,lib=None))
                child=supervisor.Custody(a)
                child.pid=a.owner+1
                child.waited=child.set_here=child.wake_eof=child.peer_eof=True
                a.receipt['body_wait4']={'returned_ns':20}
                pid=a.owner+2
                now,consumed,missed=30,False,False
                clock_error=OSError(5,'wait return clock unavailable')
                def clock():
                    nonlocal missed
                    if outcome=='clock failure' and consumed and not missed:
                        missed=True
                        raise clock_error
                    return now
                def wait(target,flags):
                    nonlocal consumed,now
                    self.assertEqual((target,flags),(pid,os.WNOHANG|supervisor.WALL))
                    self.assertFalse(consumed)
                    consumed=True
                    if outcome=='late': now=71
                    return pid,7<<8,types.SimpleNamespace(ru_maxrss=2,ru_utime=.1,ru_stime=.2)
                def make_pin(target,fd,handle,before):
                    self.assertEqual((target,fd,handle),(pid,61,62))
                    return types.SimpleNamespace(birth=2,proc_id=(1,61),handle=handle,
                        retirement_proof=lambda *_:dict(pid=pid,terminal=True))
                stack.enter_context(patch.multiple(supervisor,clock=clock,_root_view=lambda *args,**kw:[] if consumed else [pid],
                    _empty_wait=lambda:consumed,DirectPin=make_pin,_prctl=lambda *_:None,_flag=lambda *_:0))
                stack.enter_context(patch.multiple(os,open=lambda *args:61,pidfd_open=lambda *args:62))
                waited=stack.enter_context(patch.object(os,'wait4',side_effect=wait))
                closed=stack.enter_context(patch.object(os,'close'))
                a.latch(ValueError('initial refusal'))
                if outcome=='timely': child.retire(None,None)
                elif outcome=='clock failure':
                    with self.assertRaises(OSError) as failed: child.retire(None,None)
                    self.assertIs(failed.exception,clock_error)
                else:
                    with self.assertRaisesRegex(ValueError,'late retirement evidence'): child.retire(None,None)
                ret=a.receipt['retirement']
                entry,=ret['adoptees']
                self.assertEqual(entry['wait4'],dict(pid=pid,status=7<<8,exitcode=7,
                    returned_ns=None if outcome=='clock failure' else now,
                    ru_maxrss_bytes=2048,user_seconds=.1,system_seconds=.2))
                self.assertEqual(ret['status'],'REFUSED_RETIRED' if outcome=='timely' else 'RETIREMENT_UNCONFIRMED')
                self.assertEqual(ret['quarantine'],outcome!='timely')
                self.assertEqual(closed.call_args_list,[unittest.mock.call(62),unittest.mock.call(61)])
                waited.assert_called_once()

    def test_split_grant_send_receipt_survives_return_clock_failure(self):
        for outcome in ('delivered','clock failure','send failure','expired'):
            with self.subTest(outcome=outcome),supervisor.ExitStack() as stack:
                sender,receiver=socket.socketpair(socket.AF_UNIX,socket.SOCK_SEQPACKET)
                stack.enter_context(sender); stack.enter_context(receiver)
                sent=False
                clock_error=OSError(5,'send return clock unavailable')
                send_error=OSError(5,'send failed')
                original_send=supervisor._send
                record={'split_write_grants':[]}
                grant={'sequence':2,'label':'capture'}
                def send(sock,message):
                    nonlocal sent
                    if outcome=='send failure': raise send_error
                    original_send(sock,message)
                    sent=True
                def clock():
                    if sent and outcome=='clock failure': raise clock_error
                    return 30 if outcome=='expired' else 22 if sent else 20
                stack.enter_context(patch.multiple(supervisor,_send=send,clock=clock))
                def issue():
                    supervisor._acknowledge_grant(sender,2,18,done=False,policy={'cutoff_ns':30},record=record,split_grant=grant)
                if outcome=='delivered': issue()
                elif outcome=='expired':
                    with self.assertRaisesRegex(ValueError,'expired before send'): issue()
                else:
                    with self.assertRaises(OSError) as failed: issue()
                    self.assertIs(failed.exception,clock_error if outcome=='clock failure' else send_error)
                if outcome in ('clock failure','delivered'):
                    self.assertEqual(supervisor._receive(receiver),['grant',2,18])
                    self.assertEqual(record['split_write_grants'],[dict(sequence=2,label='capture',sent_ns=20,
                        accepted_ns=None,send_return_ns=None if outcome=='clock failure' else 22)])
                else:
                    self.assertFalse(sent)
                    self.assertEqual(record['split_write_grants'],[])

    def test_sample_rolls_back_pending_pins_when_scan_pin_close_fails(self):
        for census_fails in (False,True):
            with self.subTest(census_fails=census_fails),supervisor.ExitStack() as stack:
                a=supervisor.Accounting(10,500,8*supervisor.PAGESIZE,dict(interval_ns=100,max_scan_ns=100,
                    max_gap_ns=100,cancelled=lambda:None))
                a.receipt.update(samples=[dict(sequence=1,end_ns=10)],fork_begin_ns=5)
                previous={9:(19,(1,9,False))}
                a.previous=previous.copy()
                census_error=ValueError('census refused')
                first_close=OSError(5,'second scan pin close failed')
                next_close=OSError(9,'first scan pin close failed')
                def run(scan,obs,closing):
                    members={1:(0,10,False),2:(1,11,False)}
                    for pid,info in members.items(): scan.remember(pid,pid,info)
                    if census_fails: raise census_error
                    obs['members']=[supervisor._record(pid,info,1) for pid,info in members.items()]
                    return members
                def close(fd):
                    if fd==102: raise first_close
                    if fd==101: raise next_close
                stack.enter_context(patch.object(supervisor.Measurement,'run',run))
                stack.enter_context(patch.object(supervisor,'clock',return_value=20))
                dup=stack.enter_context(patch.object(os,'dup',side_effect=[101,102,201,202]))
                closed=stack.enter_context(patch.object(os,'close',side_effect=close))
                with self.assertRaises((ValueError,OSError)) as failed: a.sample('periodic',2)
                self.assertIs(failed.exception,census_error if census_fails else first_close)
                r=a.latch(failed.exception).receipt
                self.assertEqual(r['samples'],[dict(sequence=1,end_ns=10)])
                self.assertEqual(a.previous,previous)
                self.assertEqual([c.args[0] for c in closed.call_args_list],[102,101] if census_fails else [102,101,201,202])
                self.assertEqual(dup.call_count,2 if census_fails else 4)
                secondary=[(e['pid'],e['errno']) for e in r['incomplete_scan']['pin_cleanup_errors']]
                self.assertEqual(secondary,[(2,5),(1,9)] if census_fails else [(1,9)])
                with patch.object(supervisor,'_stat',side_effect=lambda fd,pid,**kw:(previous[pid][1],None)):
                    a.check_previous(previous)

    def test_refusal_clock_failure_keeps_primary_and_releases_owned_descriptors(self):
        for route in ('read','scan directory','fresh directory','replacement','old pins','condition'):
            with self.subTest(route=route), supervisor.ExitStack() as stack:
                a=supervisor.Accounting(10,500,8192,dict(interval_ns=100,grace_ns=10,reap_ns=20))
                a.active_scan={'attempts':[]}
                a.previous={1:(11,(0,1,False)),2:(12,(1,2,False))}
                primary=OSError(5,'original refusal')
                clock_error=OSError(5,'clock unavailable')
                closed=[]
                failed=False
                def refuse(*args,**kwargs):
                    nonlocal failed
                    failed=True
                    raise primary
                def clock():
                    if failed or route=='condition': raise clock_error
                    return 20
                def close(fd):
                    closed.append(fd)
                    if route=='old pins' and fd==11: refuse()
                def dup(fd):
                    if fd==12: refuse()
                    return fd+100
                stack.enter_context(patch.object(supervisor,'clock',side_effect=clock))
                stack.enter_context(patch.multiple(os,open=lambda *args,**kw:51,read=refuse,
                                                  close=close,fstat=refuse,dup=dup))
                with self.assertRaises((ValueError,OSError)) as caught:
                    if route=='read':
                        supervisor._read(None,'stat',8192)
                    elif route=='scan directory':
                        with supervisor._scan_fd(a,1,51): refuse()
                    elif route=='fresh directory':
                        supervisor.Measurement(a,2,lambda:None,stack).open_info(1)
                    elif route=='replacement':
                        scan=types.SimpleNamespace(run=lambda *_:{p:i for p,(_,i) in a.previous.items()},known=a.previous)
                        with patch.object(supervisor,'Measurement',return_value=scan): a.combined(2,lambda:None,False)
                    elif route=='old pins':
                        a.close_previous()
                    else:
                        supervisor.require(False,'original condition')
                if route=='condition': self.assertEqual(str(caught.exception),'original condition')
                else: self.assertIs(caught.exception,primary)
                expected={'condition':[],'old pins':[11,12],'replacement':[111]}.get(route,[51])
                self.assertEqual(closed,expected)
                receipt=a.latch(caught.exception).receipt
                self.assertIsNone(receipt['failure_ns'])
                child=supervisor.Custody(a)
                child.pid=2
                with patch.object(os,'wait4') as wait, self.assertRaisesRegex(ValueError,'missing original refusal timestamp'):
                    child.retire(None,None)
                wait.assert_not_called()
                ret=receipt['retirement']
                self.assertEqual((ret['status'],ret['quarantine'],ret['cutoff_ns']),
                                 ('RETIREMENT_UNCONFIRMED',True,None))

    def test_parent_cancellation_during_worker_diagnostics_wins_after_recording(self):
        for cancel in (False,True):
            with self.subTest(cancel=cancel),supervisor.ExitStack() as stack:
                pending=None
                a=supervisor.Accounting(10,1000,8192,dict(interval_ns=100,max_scan_ns=150,max_gap_ns=300,
                                                          reap_ns=100,cancelled=lambda:pending))
                identity=(120,7,True)
                a.previous={300:(41,identity)}
                obs=dict(members=[],partial_rss_bytes=0)
                a.active_scan=dict(label='periodic',start_ns=10,attempts=[obs])
                scan=supervisor.Measurement(a,120,a.check,stack)
                scan.obs=obs
                observed=[dict(tid=301,result='unknown')]
                def diagnose(*args):
                    nonlocal pending
                    if cancel: pending=signal.SIGTERM
                    return observed
                stack.enter_context(patch.multiple(supervisor,clock=lambda:20,_stat=lambda *args,**kw:(identity,0),
                    _terminal_task_names=lambda *_:['300','301'],_diagnose_terminal_workers=diagnose))
                stack.enter_context(patch.object(scan,'terminal_worker_recheck'))
                reason='parent cancellation' if cancel else 'exited leader with possible living worker threads'
                with self.assertRaisesRegex(ValueError,reason) as stopped:
                    scan.read_rows({300:identity})
                r=a.latch(stopped.exception).receipt
                self.assertIn(reason,r['failure'])
                self.assertEqual(r['incomplete_scan']['attempts'][0]['terminal_task_mismatch']['worker_states'],observed)

    def check_retirement_after_untimestamped_wait(self, origin, recovery):
        cfg=dict(tick=80,interval_ns=40,max_gap_ns=100,grace_ns=10,reap_ns=40,
                 cancelled=lambda:None,lib=None)
        account=supervisor.Accounting(10,100,8192,cfg)
        child=supervisor.Custody(account)
        body,first,second=(account.owner+i for i in (1,2,3))
        child.pid,child.handle,child.set_here=body,40,True
        adoptees=[first,second] if origin=='adoptee' else [first]
        missing_pid=first if origin=='adoptee' else body
        if origin=='adoptee':
            child.waited=True
            account.receipt['body_wait4']=dict(pid=body,exitcode=0,returned_ns=15)
        handles={first:62,second:64}
        waited,acquired,proven,closed=[],[],[],[]
        now=20
        retiring=pending=missed=False
        no_timestamp=OSError(5,'consumed wait timestamp unavailable')
        unavailable=OSError(5,'retirement clock still unavailable')
        close_error=OSError(5,'last adoptee pin close')
        def clock():
            nonlocal pending,missed
            if pending:
                pending=False
                missed=True
                raise no_timestamp
            if retiring and missed:
                if recovery=='unavailable': raise unavailable
                if recovery=='at cutoff': return 60
            return now
        def remaining():
            return [pid for pid in adoptees if pid not in waited]
        def census(*args,before):
            before()
            return remaining() if child.waited else [body]
        def wait(pid,options):
            nonlocal pending
            self.assertEqual(options,os.WNOHANG|supervisor.WALL)
            self.assertNotIn(pid,waited)
            self.assertTrue(pid==body or proven.count(pid)==2)
            waited.append(pid)
            pending=pid==missing_pid
            return pid,0,types.SimpleNamespace(ru_maxrss=2,ru_utime=.1,ru_stime=.2)
        def pin(pid,proc,handle,before):
            before()
            self.assertEqual((proc,handle),(handles[pid]-1,handles[pid]))
            acquired.append(pid)
            def prove(account,before):
                before()
                proven.append(pid)
                return dict(pid=pid,terminal=True)
            return types.SimpleNamespace(birth=11,proc_id=(1,proc),handle=handle,retirement_proof=prove)
        def close(fd):
            closed.append(fd)
            if recovery=='close failure' and fd==handles[adoptees[-1]]: raise close_error
        peer=types.SimpleNamespace(recv=unittest.mock.Mock(return_value=b''))
        poll=types.SimpleNamespace(register=lambda *args:None,poll=lambda _: [(72,supervisor.select.POLLHUP)])
        with supervisor.ExitStack() as stack:
            stack.enter_context(patch.multiple(supervisor,clock=clock,DirectPin=pin,_root_view=census,
                _empty_wait=lambda:not remaining()))
            stack.enter_context(patch.multiple(os,wait4=wait,close=close,
                open=lambda path,flags:handles[int(path.rsplit('/',1)[1])]-1,pidfd_open=lambda pid,flags:handles[pid]))
            wake=stack.enter_context(patch.object(os,'read',return_value=b''))
            stack.enter_context(patch.object(supervisor.select,'poll',return_value=poll))
            signaled=stack.enter_context(patch.object(signal,'pidfd_send_signal'))
            restore=stack.enter_context(patch.object(supervisor,'_prctl'))
            primary=ValueError('phase refused')
            if origin=='monitor':
                with patch.object(supervisor.select,'select',return_value=([child.handle],[],[])), \
                     self.assertRaises(OSError) as monitor:
                    supervisor._monitor(account,child,peer,71)
                self.assertIs(monitor.exception,no_timestamp)
                primary=no_timestamp
            receipt=account.latch(primary).receipt
            now,retiring=30,True
            with self.assertRaises((ValueError,OSError)) as stopped:
                child.retire(peer,71)
            if origin=='monitor':
                self.assertRegex(str(stopped.exception),'missing timely original receipt')
            else:
                self.assertIs(stopped.exception,no_timestamp)
            ret=receipt['retirement']
            progressed=recovery in ('recovered','close failure')
            expected=adoptees if progressed else ([first] if origin=='adoptee' else [])
            self.assertEqual(acquired,expected)
            self.assertEqual(proven,[pid for pid in expected for _ in range(2)])
            self.assertEqual(waited,([] if origin=='adoptee' else [body])+expected)
            self.assertEqual(closed,[fd for pid in expected for fd in (handles[pid],handles[pid]-1)])
            waits=[row['wait4'] for row in ret['adoptees']]
            self.assertEqual([(row['pid'],row['returned_ns']) for row in waits],
                             [(pid,None if pid==missing_pid else 30) for pid in expected])
            self.assertEqual(receipt['body_wait4']['returned_ns'],15 if origin=='adoptee' else None)
            self.assertEqual((ret['status'],ret['quarantine'],receipt['quarantine'],child.set_here),
                             ('RETIREMENT_UNCONFIRMED',True,True,True))
            self.assertEqual(ret['cutoff_ns'],60)
            self.assertEqual((ret['all_eligible_echild'],ret['wake_eof'],ret['peer_eof'],
                              ret.get('prior_pins_checked',False)),(progressed,)*4)
            self.assertEqual((wake.call_count,peer.recv.call_count),(int(progressed),)*2)
            self.assertEqual(receipt['failure'],f'{type(primary).__name__}: {primary}')
            if recovery=='close failure': self.assertIn('secondary: '+repr(close_error),receipt['cleanup'])
            signaled.assert_not_called()
            restore.assert_not_called()

    def test_original_wait_timestamp_failure_preserves_bounded_adoptee_cleanup(self):
        for origin in ('monitor','retire'):
            for recovery in ('recovered','unavailable','at cutoff','close failure'):
                with self.subTest(origin=origin,recovery=recovery):
                    self.check_retirement_after_untimestamped_wait(origin,recovery)

    def test_adoptee_wait_timestamp_failure_preserves_bounded_peer_cleanup(self):
        for recovery in ('recovered','unavailable','at cutoff','close failure'):
            with self.subTest(recovery=recovery):
                self.check_retirement_after_untimestamped_wait('adoptee',recovery)

    def test_consumed_original_wait_survives_timestamp_failure(self):
        for outcome in ('timely','late','failed timestamp','empty then recovered'):
            with self.subTest(outcome=outcome),supervisor.ExitStack() as stack:
                a=supervisor.Accounting(10,90,8192,dict(interval_ns=20,grace_ns=10,reap_ns=30))
                child=supervisor.Custody(a)
                child.pid=305
                usage=types.SimpleNamespace(ru_maxrss=2,ru_utime=.1,ru_stime=.2)
                unavailable=False
                now=30
                clock_error=OSError(5,'wait timestamp unavailable')
                def clock():
                    nonlocal unavailable
                    if unavailable:
                        unavailable=False
                        raise clock_error
                    return now
                def wait(pid,flags):
                    nonlocal unavailable,now
                    self.assertEqual((pid,flags),(305,os.WNOHANG|supervisor.WALL))
                    if outcome=='late': now=41
                    if outcome in ('failed timestamp','empty then recovered') and waited.call_count==1:
                        unavailable=True
                        if outcome=='empty then recovered': return 0,0,None
                    return pid,0,usage
                stack.enter_context(patch.multiple(supervisor,clock=clock,_root_view=lambda *args,**kw:[]))
                waited=stack.enter_context(patch.object(os,'wait4',side_effect=wait))
                if outcome=='timely':
                    self.assertTrue(child.reap(40))
                elif outcome=='late':
                    with self.assertRaisesRegex(ValueError,'late original body wait4'): child.reap(40)
                else:
                    with self.assertRaises(OSError) as refused: child.reap(40)
                    self.assertIs(refused.exception,clock_error)
                    if outcome=='empty then recovered':
                        self.assertFalse(child.waited)
                        self.assertIsNone(a.receipt['body_wait4'])
                        self.assertTrue(child.reap(40))
                    else:
                        a.latch(refused.exception)
                        with self.assertRaisesRegex(ValueError,'missing timely original receipt'): child.reap(40)
                        local,peer=socket.socketpair()
                        stack.enter_context(local); stack.enter_context(peer)
                        peer.shutdown(socket.SHUT_WR)
                        wake,writer=os.pipe()
                        os.close(writer); stack.callback(os.close,wake)
                        with patch.object(supervisor,'_empty_wait',return_value=True), \
                             self.assertRaisesRegex(ValueError,'missing timely original receipt'):
                            child.retire(local,wake)
                        self.assertTrue(a.receipt['retirement']['quarantine'])
                        self.assertTrue(child.wake_eof and child.peer_eof)
                self.assertTrue(child.waited)
                row=a.receipt['body_wait4']
                self.assertEqual((row['pid'],row['status'],row['exitcode'],row['ru_maxrss_bytes']),(305,0,0,2048))
                self.assertEqual(row['returned_ns'],None if outcome=='failed timestamp' else now)
                self.assertEqual(waited.call_count,2 if outcome=='empty then recovered' else 1)

    def test_sample_installs_pins_only_after_receipt_acceptance(self):
        for case in ('timely','slow old close','failed old close','late evidence','capacity'):
            with self.subTest(case=case),supervisor.ExitStack() as stack:
                now=10
                a=supervisor.Accounting(10,1000,8*supervisor.PAGESIZE,dict(interval_ns=100,max_scan_ns=20,
                    max_gap_ns=300,cancelled=lambda:None))
                a.receipt['fork_begin_ns']=5
                previous={1:(11,(0,1,False)),2:(12,(1,2,False))}
                proposed={1:(21,(0,1,False)),3:(23,(1,3,False))}
                a.previous=previous.copy()
                accepted=[dict(sequence=1,end_ns=10)]
                a.receipt['samples']=accepted.copy()
                def run(scan,obs,closing):
                    scan.known.update(proposed)
                    obs['members']=[supervisor._record(pid,info,1) for pid,(_,info) in proposed.items()]
                    return {pid:info for pid,(_,info) in proposed.items()}
                closed=[]
                committed=[]
                def close(fd):
                    nonlocal now
                    closed.append(fd)
                    if fd in (11,12):
                        committed.append((len(a.receipt['samples']),set(a.previous)))
                        if case=='slow old close': now=31
                        if fd==11 and case=='failed old close': raise OSError(5,'superseded descriptor close')
                def cpu():
                    nonlocal now
                    if cpu_probe.call_count==2 and case=='late evidence': now=31
                    return 10
                stack.enter_context(patch.object(supervisor,'clock',side_effect=lambda:now))
                stack.enter_context(patch.object(supervisor.Measurement,'run',run))
                stack.enter_context(patch.multiple(os,dup=lambda fd:fd+100,close=close))
                cpu_probe=stack.enter_context(patch.object(supervisor.time,'process_time_ns',side_effect=cpu))
                if case=='capacity': stack.enter_context(patch.object(supervisor,'MAX_SAMPLES',1))
                if case in ('late evidence','capacity'):
                    with self.assertRaises(ValueError): a.sample('periodic',3)
                    self.assertEqual(a.receipt['samples'],accepted)
                    self.assertEqual(a.previous,previous)
                    self.assertEqual((closed,committed),([121,123],[]))
                    with patch.object(supervisor,'_stat',side_effect=lambda fd,pid,**kw:(previous[pid][1],None)):
                        a.check_previous(previous)
                else:
                    if case=='failed old close':
                        with self.assertRaisesRegex(OSError,'superseded descriptor close'): a.sample('periodic',3)
                        self.assertTrue(a.receipt['prior_pin_check_unavailable'])
                    else:
                        sample=a.sample('periodic',3)
                        self.assertEqual((sample['sequence'],sample['end_ns'],sample['complete']),(2,10,True))
                    self.assertEqual(a.previous,{pid:(fd+100,info) for pid,(fd,info) in proposed.items()})
                    self.assertEqual(committed,[(2,{1,3}),(2,{1,3})])
                    self.assertEqual(closed,[11,12])

    def test_overlap_counts_only_progress_after_the_rooted_endpoint(self):
        for progress_in_window in (False, True):
            with self.subTest(progress_in_window=progress_in_window), supervisor.ExitStack() as stack:
                now, counter = 100, 10
                first = {1:(0,1,False), 2:(1,2,False)}
                headroom = {}
                account = types.SimpleNamespace(owner=1, previous={p:(p,info) for p,info in first.items()},
                    progress=object(), receipt={'headroom_attempt':headroom}, cfg={'tick':100,'interval_ns':100})
                scan = supervisor.Measurement(account,2,lambda:now,stack)
                def rooted():
                    nonlocal counter
                    counter += 2
                    return first
                def pause(seconds):
                    nonlocal now, counter
                    self.assertEqual(seconds,100/1e9)
                    now += 100
                    if progress_in_window:
                        counter += 2
                stack.enter_context(patch.object(scan,'rooted',side_effect=rooted))
                stack.enter_context(patch.object(scan,'read_rows'))
                flat = stack.enter_context(patch.object(scan,'flat',return_value=first))
                stack.enter_context(patch.object(supervisor,'_stat',side_effect=lambda fd,pid,before=None:(first[pid],None)))
                stack.enter_context(patch.object(supervisor,'_units',side_effect=lambda _:counter))
                sleep = stack.enter_context(patch.object(supervisor.time,'sleep',side_effect=pause))
                if progress_in_window:
                    self.assertEqual(scan.run({},False),first)
                    flat.assert_called_once_with(first)
                else:
                    with self.assertRaisesRegex(ValueError,'progress'):
                        scan.run({},False)
                    flat.assert_not_called()
                sleep.assert_called_once()
                self.assertEqual(headroom['overlap_wait']['units_before_left'],12)
                self.assertEqual(headroom['overlap_wait']['observed_units'],counter)

    def test_endpoint_reads_and_absence_probes_obey_scan_cutoff(self):
        membership={1:(0,10,False),2:(1,11,False),3:(2,12,False)}
        for crossing in ('none','pinned stat','absence stat','numeric absence'):
            with self.subTest(crossing=crossing), supervisor.ExitStack() as stack:
                now=10
                calls=[]
                def check():
                    supervisor.require(now<20,'scan cutoff')
                def record(op,pid):
                    nonlocal now
                    calls.append((op,pid))
                    self.assertLess(now,20,'started another probe beyond the scan cutoff')
                    if op==crossing: now=20
                account=types.SimpleNamespace(owner=1,progress=None,active_scan={},
                    previous={pid:(100+pid,info) for pid,info in membership.items()})
                scan=supervisor.Measurement(account,2,check,stack)
                second=dict(membership)
                if crossing in ('absence stat','numeric absence'): del second[3]
                def pinned(fd,pid,before=None):
                    if before is not None: before()
                    self.assertEqual(fd,100+pid)
                    if pid not in second:
                        record('absence stat',pid)
                        raise FileNotFoundError(2,'gone')
                    record('pinned stat',pid)
                    return membership[pid],None
                def absent(path,*,follow_symlinks):
                    self.assertEqual(path,'/proc/3')
                    record('numeric absence',3)
                    raise FileNotFoundError(2,'gone')
                def inode(fd):
                    record('pin inode',fd-100)
                    return types.SimpleNamespace(st_dev=1,st_ino=fd)
                stack.enter_context(patch.object(scan,'rooted',return_value=membership))
                stack.enter_context(patch.object(scan,'flat',return_value=second))
                stack.enter_context(patch.object(scan,'read_rows'))
                stack.enter_context(patch.object(supervisor,'_stat',side_effect=pinned))
                stack.enter_context(patch.object(os,'stat',side_effect=absent))
                stack.enter_context(patch.object(os,'fstat',side_effect=inode))
                if crossing=='none':
                    self.assertEqual(scan.run({},False),membership)
                    self.assertCountEqual(calls,[('pinned stat',pid) for pid in membership])
                else:
                    with self.assertRaisesRegex(ValueError,'scan cutoff'):
                        scan.run({},False)
                    self.assertEqual(calls[-1][0],crossing)

    def test_worker_diagnostic_preserves_probe_and_descriptor_close_evidence(self):
        for failed in ('read only','close only','both','gone and close'):
            with self.subTest(failed=failed), supervisor.ExitStack() as stack:
                account=supervisor.Accounting(10,1000,8192,dict(interval_ns=100,max_scan_ns=150,max_gap_ns=300,reap_ns=100))
                leader,tid=300,301
                identity=(120,7,True)
                account.previous={leader:(41,identity)}
                obs=dict(members=[],partial_rss_bytes=0)
                account.active_scan=dict(label='periodic',start_ns=10,attempts=[obs])
                scan=supervisor.Measurement(account,120,lambda:20,stack)
                scan.obs=obs
                read_error=FileNotFoundError(2,'task gone') if failed=='gone and close' else OSError(5,'task stat')
                def stat(fd,pid,before=None,*,rss=False):
                    if rss: return identity,0
                    self.assertEqual((fd,pid),(51,tid))
                    if failed!='close only': raise read_error
                    return (120,8,True),None
                stack.enter_context(patch.object(supervisor,'clock',return_value=20))
                stack.enter_context(patch.object(scan,'terminal_worker_recheck'))
                stack.enter_context(patch.object(supervisor,'_terminal_task_names',return_value=[str(leader),str(tid)]))
                stack.enter_context(patch.object(supervisor,'_stat',side_effect=stat))
                stack.enter_context(patch.object(supervisor,'_status',return_value={}))
                stack.enter_context(patch.object(os,'open',return_value=51))
                closed=stack.enter_context(patch.object(os,'close',side_effect=None if failed=='read only' else OSError(9,'task close')))
                with self.assertRaisesRegex(ValueError,'exited leader with possible living worker threads') as caught:
                    scan.read_rows({leader:identity})
                receipt=account.latch(caught.exception).receipt
                self.assertEqual(receipt['failure'],'ValueError: exited leader with possible living worker threads')
                row,=receipt['incomplete_scan']['attempts'][0]['terminal_task_mismatch']['worker_states']
                self.assertEqual((row['tid'],row['result']),(tid,'unknown'))
                self.assertEqual(row['reason'],'gone_during_read' if failed=='gone and close' else 'unreadable_or_unstable')
                self.assertEqual(row.get('probe_error'),None if failed=='close only' else
                                 dict(error=type(read_error).__name__,errno=read_error.errno))
                self.assertEqual(row.get('descriptor_close_error'),None if failed=='read only' else dict(error='OSError',errno=9))
                closed.assert_called_once_with(51)

    def test_previous_pin_close_records_each_failure_and_keeps_first(self):
        account=supervisor.Accounting(10,200,8192,dict(interval_ns=100))
        pins={pid:pid+100 for pid in range(1,12)}
        account.previous={pid:(fd,(0,1,False)) for pid,fd in pins.items()}
        failures={fd:OSError(5 if pid%2 else 9,'pin close') for pid,fd in pins.items() if pid!=3}
        def close(fd):
            if fd in failures: raise failures[fd]
        with patch.object(os,'close',side_effect=close) as closed:
            with self.assertRaises(OSError) as caught:
                account.close_previous()
        self.assertIs(caught.exception,failures[pins[1]])
        self.assertEqual([call.args[0] for call in closed.call_args_list],list(pins.values()))
        self.assertEqual(account.previous,{})
        receipt=account.latch(caught.exception).receipt
        self.assertTrue(receipt['prior_pin_check_unavailable'])
        self.assertEqual(receipt.get('prior_pin_close_errors',[]),[
            dict(pid=pid,error='OSError',errno=failures[fd].errno)
            for pid,fd in pins.items() if fd in failures])
        self.assertEqual(receipt['failure_errno'],failures[pins[1]].errno)

    def test_lost_prior_pin_refuses_retirement_after_stream_cleanup(self):
        for failure in ('old close', 'duplicate'):
            with self.subTest(failure=failure), supervisor.ExitStack() as stack:
                a=supervisor.Accounting(10,200,8192,dict(interval_ns=100,grace_ns=5,reap_ns=30,lib=None))
                child=supervisor.Custody(a)
                owner,child.pid=a.owner,a.owner+1
                rows={owner:(0,1,False),child.pid:(owner,2,False)}
                a.previous={owner:(11,rows[owner]),child.pid:(12,rows[child.pid])}
                a.active_scan={'attempts':[]}
                scan=types.SimpleNamespace(run=lambda *_:rows,known=a.previous)
                primary=OSError(5,failure)
                def duplicate(fd):
                    if failure=='duplicate' and fd==12: raise primary
                    return fd+100
                def close(fd):
                    if failure=='old close' and fd==11: raise primary
                def pinned(fd,pid,*,before=None):
                    if pid==owner: return rows[owner],None
                    raise FileNotFoundError()
                stack.enter_context(patch.object(supervisor,'clock',return_value=20))
                stack.enter_context(patch.object(supervisor,'Measurement',return_value=scan))
                stack.enter_context(patch.object(os,'dup',side_effect=duplicate))
                stack.enter_context(patch.object(os,'close',side_effect=close))
                with self.assertRaises(OSError) as refused: a.combined(child.pid,lambda:None,False)
                self.assertIs(refused.exception,primary)
                receipt=a.latch(primary).receipt
                child.waited=child.set_here=child.wake_eof=child.peer_eof=True
                receipt['body_wait4']={'returned_ns':20}
                stack.enter_context(patch.object(supervisor,'_root_view',return_value=[]))
                stack.enter_context(patch.object(supervisor,'_empty_wait',return_value=True))
                stack.enter_context(patch.object(supervisor,'_flag',return_value=0))
                restore=stack.enter_context(patch.object(supervisor,'_prctl'))
                stack.enter_context(patch.object(supervisor,'_stat',side_effect=pinned))
                stack.enter_context(patch.object(os,'stat',side_effect=FileNotFoundError()))
                if failure=='old close':
                    with self.assertRaisesRegex(ValueError,'prior pin identity checks unavailable'):
                        child.retire(None,None)
                    restore.assert_not_called()
                else:
                    child.retire(None,None)
                    restore.assert_called_once()
                ret=receipt['retirement']
                self.assertTrue(ret['wake_eof'] and ret['peer_eof'])
                self.assertEqual(ret['quarantine'],failure=='old close')
                self.assertTrue(ret['all_eligible_echild'])
                self.assertEqual(ret['status'],'RETIREMENT_UNCONFIRMED' if failure=='old close' else 'REFUSED_RETIRED')
                self.assertEqual(receipt['failure_errno'],primary.errno)

    def test_adoptee_constructor_observes_cutoff_before_each_identity_probe(self):
        for crossing in ('proc inode','pidfd inode','stat data','timely'):
            with self.subTest(crossing=crossing), supervisor.ExitStack() as stack:
                now,end,pid=20,30,403
                probes,closed,reaped=[],[],[]
                def before():
                    supervisor.require(now<end,'adoptee cutoff')
                def record(name):
                    nonlocal now
                    probes.append((name,now))
                    if name==crossing: now=end
                def identity(fd):
                    record('proc inode' if fd==61 else 'pidfd inode')
                    return [1,fd,0]
                def open_file(path,flags,*,dir_fd=None):
                    if path=='stat':
                        self.assertEqual(dir_fd,61)
                        record('stat open')
                        return 63
                    self.assertEqual(path,'/proc/'+str(pid))
                    return 61
                def read_file(fd,size):
                    self.assertEqual(fd,63)
                    record('stat EOF' if size==1 else 'stat data')
                    fields=['Z']+['0']*21
                    fields[1],fields[19]='400','91'
                    return b'' if size==1 else (f'{pid} (adopted) '+' '.join(fields)).encode()
                def reap(child,flags):
                    reaped.append(child)
                    return child,0,types.SimpleNamespace(ru_maxrss=0,ru_utime=0,ru_stime=0)
                a=types.SimpleNamespace(owner=400,receipt={'cleanup':[]},active_scan=None)
                ret={'adoptees':[]}
                stack.enter_context(patch.object(supervisor,'clock',side_effect=lambda:now))
                stack.enter_context(patch.object(supervisor,'_root_view',side_effect=lambda *a,**k:[] if reaped else [pid]))
                stack.enter_context(patch.object(supervisor,'_empty_wait',side_effect=lambda:bool(reaped)))
                stack.enter_context(patch.object(supervisor,'_fd_identity',side_effect=identity))
                proof=stack.enter_context(patch.object(supervisor.DirectPin,'retirement_proof',return_value={'terminal':True}))
                stack.enter_context(patch.multiple(os,open=open_file,read=read_file,close=closed.append,
                    pidfd_open=lambda *_:62,wait4=reap))
                child=supervisor.Custody(a)
                if crossing=='timely':
                    child.drain_adoptees(ret,before,before)
                    self.assertEqual(reaped,[pid])
                    self.assertEqual(proof.call_count,2)
                    self.assertEqual(ret['adoptees'][0]['wait4']['pid'],pid)
                else:
                    with self.assertRaisesRegex(ValueError,'adoptee cutoff'):
                        child.drain_adoptees(ret,before,before)
                    proof.assert_not_called()
                    self.assertEqual(ret['adoptees'],[])
                    self.assertEqual(reaped,[])
                self.assertTrue(all(start<end for _,start in probes),probes)
                self.assertEqual(closed,([63] if crossing in ('stat data','timely') else [])+[62,61])

    def test_retirement_receipt_keeps_nested_proc_close_error(self):
        for close_fails in (False,True):
            with self.subTest(close_fails=close_fails), supervisor.ExitStack() as stack:
                primary=ValueError('initial refusal')
                status_error=OSError(13,'publisher status unreadable')
                close_error=OSError(5,'publisher status close failed')
                closed=[]
                custody=supervisor.Custody
                def already_waited(a):
                    child=custody(a)
                    child.pid=a.owner+1
                    child.waited=child.set_here=child.wake_eof=child.peer_eof=True
                    a.cfg['lib']=None
                    a.receipt['body_wait4']={'returned_ns':20}
                    return child
                def open_file(path,flags,*,dir_fd=None):
                    if path=='status':
                        self.assertEqual(dir_fd,61)
                        return 62
                    self.assertEqual(path,'/proc/'+str(os.getpid()))
                    return 61
                def close(fd):
                    closed.append(fd)
                    if close_fails and fd==62: raise close_error
                stack.enter_context(patch.object(supervisor,'_invoked_by',None))
                stack.enter_context(patch.object(supervisor,'clock',return_value=20))
                stack.enter_context(patch.object(supervisor,'Custody',side_effect=already_waited))
                stack.enter_context(patch.object(supervisor.Accounting,'sample',side_effect=primary))
                stack.enter_context(patch.object(supervisor,'_wait_disposition'))
                stack.enter_context(patch.object(os,'listdir',return_value=[str(os.getpid())]))
                stack.enter_context(patch.object(os,'open',side_effect=open_file))
                stack.enter_context(patch.object(os,'read',side_effect=status_error))
                stack.enter_context(patch.object(os,'close',side_effect=close))
                settings=dict(supervisor.TIMING,cancelled=lambda:None,parent_only_fds=())
                with self.assertRaises(supervisor.SupervisionError) as refused:
                    supervisor.supervise(lambda _:None,entry_ns=10,deadline_ns=10**10,rss_limit=8192,settings=settings)
                self.assertIs(refused.exception.__cause__,primary)
                receipt=refused.exception.receipt
                self.assertEqual(receipt['failure'],'ValueError: initial refusal')
                ret=receipt['retirement']
                self.assertEqual((ret['status'],ret['quarantine'],ret['error'],ret['errno']),
                                 ('RETIREMENT_UNCONFIRMED',True,str(status_error),13))
                self.assertCountEqual(receipt['cleanup'],['retirement: '+repr(status_error)]+
                                     (['secondary: '+repr(close_error)] if close_fails else []))
                self.assertEqual(closed,[62,61])

    def test_adoptee_proof_refusal_only_drains_independently_proven_peers(self):
        for case in ('initial proof','renewed proof','peer becomes terminal','refused disappears','clock before EOF','local then cutoff',
                     'root census','kernel census','shared clock','proof cutoff','system resource'):
            with self.subTest(case=case), supervisor.ExitStack() as stack:
                a=supervisor.Accounting(10,1000,8192,dict(interval_ns=20,grace_ns=10,reap_ns=40,lib=None))
                child=supervisor.Custody(a)
                child.pid=a.owner+1
                child.waited=child.set_here=True
                a.receipt['body_wait4']={'returned_ns':20}
                first,second=a.owner+2,a.owner+3
                handles={first:62,second:64}
                acquired,proofs,closed,waited,signaled=[],[],[],[],[]
                now,clock_refuses=20,False
                ready=case!='peer becomes terminal'
                local=OSError(supervisor.errno.EIO,'candidate proc read failed')
                global_error=OSError(supervisor.errno.EIO,'publisher observation failed')
                resource_error=OSError(supervisor.errno.EMFILE,'no descriptor headroom')
                def clock():
                    nonlocal clock_refuses
                    if clock_refuses:
                        clock_refuses=False
                        raise global_error
                    return now
                def census(*args,**kwargs):
                    if case=='root census': raise global_error
                    if case=='refused disappears' and second in waited: return []
                    return [pid for pid in (first,second) if pid not in waited]
                def make_pin(pid,proc,handle,before):
                    self.assertEqual((proc,handle),(handles[pid]-1,handles[pid]))
                    acquired.append(pid)
                    def prove(account,before):
                        nonlocal now,clock_refuses
                        proofs.append(pid)
                        if pid==first:
                            if case=='system resource': raise resource_error
                            if case=='proof cutoff': now=60
                            if case=='shared clock': clock_refuses=True
                            before()
                            if case=='local then cutoff': now=60
                            if case!='renewed proof' or proofs.count(pid)==2: raise local
                            return dict(pid=pid,terminal=False)
                        before()
                        return dict(pid=pid,terminal=ready)
                    return types.SimpleNamespace(birth=11,proc_id=(1,proc),handle=handle,retirement_proof=prove)
                def mark_terminal(readers,*unused):
                    nonlocal ready
                    self.assertEqual(readers,[handles[second]])
                    ready=True
                    return readers,[],[]
                def reap(pid,flags):
                    self.assertEqual(flags,os.WNOHANG|supervisor.WALL)
                    waited.append(pid)
                    return pid,0,types.SimpleNamespace(ru_maxrss=1,ru_utime=0,ru_stime=0)
                observations=[]
                def read_wake(fd,size):
                    self.assertEqual((fd,size),(71,4096))
                    observations.append('wake')
                    return b''
                def read_peer(size):
                    self.assertEqual(size,supervisor.MAX_PACKET)
                    observations.append('peer')
                    return b''
                def prior(current,*,before):
                    before()
                    observations.append('prior')
                def empty_wait():
                    nonlocal clock_refuses
                    if case=='clock before EOF' and second in waited: clock_refuses=True
                    return case=='kernel census' or (case=='refused disappears' and second in waited)
                stack.enter_context(patch.multiple(supervisor,clock=clock,_root_view=census,DirectPin=make_pin,
                    _empty_wait=empty_wait))
                stack.enter_context(patch.multiple(os,open=lambda path,flags:handles[int(path.split('/')[-1])]-1,
                    pidfd_open=lambda pid,flags:handles[pid],close=closed.append,wait4=reap,read=read_wake))
                poll=types.SimpleNamespace(register=lambda *args:None,poll=lambda _: [(72,supervisor.select.POLLHUP)])
                stack.enter_context(patch.object(supervisor.select,'poll',return_value=poll))
                stack.enter_context(patch.object(a,'check_previous',side_effect=prior))
                stack.enter_context(patch.object(signal,'pidfd_send_signal',side_effect=lambda fd,sig:signaled.append(fd)))
                stack.enter_context(patch.object(supervisor.select,'select',side_effect=mark_terminal))
                restore=stack.enter_context(patch.object(supervisor,'_prctl'))
                receipt=a.latch(ValueError('original refusal')).receipt
                now=30  # The grace period is over, while proof and targeted wait are still allowed.
                with self.assertRaises((OSError,ValueError)) as caught:
                    child.retire(types.SimpleNamespace(recv=read_peer),71)
                ret=receipt['retirement']
                self.assertEqual(receipt['failure'],'ValueError: original refusal')
                self.assertEqual((ret['status'],ret['quarantine'],receipt['quarantine']),
                                 ('RETIREMENT_UNCONFIRMED',True,True))
                self.assertTrue(child.set_here)
                restore.assert_not_called()
                local_cases=('initial proof','renewed proof','peer becomes terminal','refused disappears','clock before EOF','local then cutoff')
                if case in local_cases:
                    self.assertIs(caught.exception,local)
                    self.assertEqual(ret['unproven_candidates'],[dict(pid=first,error=repr(local),errno=local.errno)])
                elif case in ('root census','shared clock','system resource'):
                    self.assertIs(caught.exception,resource_error if case=='system resource' else global_error)
                else:
                    reason='ECHILD conflicts' if case=='kernel census' else 'shared retirement cutoff exhausted'
                    self.assertIn(reason,str(caught.exception))
                if case not in local_cases:
                    self.assertNotIn('unproven_candidates',ret)
                checked=case in ('initial proof','renewed proof','peer becomes terminal','refused disappears')
                drained=checked or case=='clock before EOF'
                self.assertEqual(observations,['wake','peer','prior'] if checked else [])
                self.assertEqual((ret['wake_eof'],ret['peer_eof'],ret.get('prior_pins_checked',False)),(checked,)*3)
                self.assertEqual(ret['all_eligible_echild'],case=='refused disappears')
                self.assertEqual(waited,[second] if drained else [])
                self.assertEqual([row['wait4']['pid'] for row in ret['adoptees'] if 'wait4' in row],waited)
                self.assertEqual(signaled,[handles[second]] if case=='peer becomes terminal' else [])
                expected=[] if case in ('root census','kernel census') else [first]
                if drained: expected.append(second)
                self.assertEqual(acquired,expected)
                self.assertEqual(closed,[fd for pid in expected for fd in (handles[pid],handles[pid]-1)])
                self.assertEqual(proofs.count(first),2 if case=='renewed proof' else int(first in expected))
                secondary=None
                if case=='clock before EOF': secondary=global_error
                elif case=='local then cutoff': secondary=ValueError('shared retirement cutoff exhausted')
                elif checked and case!='refused disappears': secondary=ValueError('remaining direct child debt')
                self.assertEqual(receipt['cleanup'],['secondary: '+repr(secondary)] if secondary else [])

    def test_adoptee_close_failure_keeps_other_original_pins_in_bounded_drain(self):
        for outcome in ('clean','first close','both closes','later proof','cutoff',
                        'wake open','peer late','prior refusal'):
            with self.subTest(outcome=outcome):
                now=20
                account=supervisor.Accounting(10,100,8192,dict(interval_ns=20,grace_ns=10,reap_ns=40,lib=None))
                first,second=account.owner+2,account.owner+3
                handles={first:62,second:64}
                usage=types.SimpleNamespace(ru_maxrss=1,ru_utime=0,ru_stime=0)
                closed,acquired,targets,reaped=[],[],[],[]
                ready=False
                close_error=OSError(5,'first adoptee pin close')
                second_close=OSError(9,'second adoptee pin close')
                proof_error=ValueError('second adoptee lost identity')
                def make_pin(pid,proc,handle,before=None):
                    if before is not None: before()
                    self.assertEqual((proc,handle),(handles[pid]-1,handles[pid]))
                    acquired.append(pid)
                    def prove(account,before):
                        before()
                        if ready: targets.append((pid,proc,handle))
                        if ready and pid==second and outcome=='later proof': raise proof_error
                        return {'pid':pid,'terminal':ready}
                    return types.SimpleNamespace(birth=11,proc_id=(1,proc),handle=handle,retirement_proof=prove)
                def mark_ready(readers,*args):
                    nonlocal ready
                    self.assertEqual(readers,[handles[first],handles[second]])
                    ready=True
                    return readers,[],[]
                def reap(pid,options):
                    self.assertEqual(options,os.WNOHANG|supervisor.WALL)
                    reaped.append(pid)
                    return pid,0,usage
                def close(fd):
                    nonlocal now
                    closed.append(fd)
                    if fd==handles[first] and outcome!='clean':
                        if outcome=='cutoff': now=60
                        raise close_error
                    if fd==handles[second] and outcome=='both closes': raise second_close
                def remaining(*args,**kwargs):
                    return [pid for pid in (first,second) if pid not in reaped]
                observations=[]
                wake_open=BlockingIOError(11,'wake writer remains')
                prior_error=ValueError('prior pin identity refused')
                def wake_read(fd,size):
                    self.assertEqual((fd,size),(71,4096))
                    observations.append('wake')
                    if outcome=='wake open': raise wake_open
                    return b''
                def peer_read(size):
                    nonlocal now
                    self.assertEqual(size,supervisor.MAX_PACKET)
                    observations.append('peer')
                    if outcome=='peer late': now=61
                    return b''
                def check_prior(current,*,before):
                    before()
                    self.assertEqual(set(current),{account.owner})
                    observations.append('prior')
                    if outcome=='prior refusal': raise prior_error
                child=supervisor.Custody(account)
                child.pid=account.owner+1
                child.waited=child.set_here=True
                peer_socket=types.SimpleNamespace(recv=peer_read)
                poller=types.SimpleNamespace(register=lambda *args:None,poll=lambda _: [(72,supervisor.select.POLLHUP)])
                account.receipt['body_wait4']={'returned_ns':20}
                with supervisor.ExitStack() as fixtures:
                    for name,value in (('clock',lambda:now),('DirectPin',make_pin),('_root_view',remaining),
                                       ('_empty_wait',lambda:not remaining()),('_prctl',lambda *args:None),
                                       ('_flag',lambda *args:0)):
                        fixtures.enter_context(patch.object(supervisor,name,value))
                    for name,value in (('open',lambda path,flags:handles[int(path.rsplit('/',1)[1])]-1),
                                       ('pidfd_open',lambda pid,flags:handles[pid]),('wait4',reap),('close',close),('read',wake_read)):
                        fixtures.enter_context(patch.object(os,name,value))
                    fixtures.enter_context(patch.object(supervisor.select,'select',side_effect=mark_ready))
                    fixtures.enter_context(patch.object(supervisor.select,'poll',return_value=poller))
                    fixtures.enter_context(patch.object(account,'check_previous',side_effect=check_prior))
                    stop=fixtures.enter_context(patch.object(signal,'pidfd_send_signal'))
                    receipt=account.latch(ValueError('original refusal')).receipt
                    if outcome=='clean':
                        child.retire(peer_socket,71)
                    else:
                        with self.assertRaises(OSError) as caught: child.retire(peer_socket,71)
                        self.assertIs(caught.exception,close_error)
                    stop.assert_not_called()
                self.assertEqual(acquired,[first,second])
                self.assertEqual(closed,[62,61,64,63])
                self.assertEqual(targets,[(first,61,62)]+([] if outcome=='cutoff' else [(second,63,64)]))
                expected=[first] if outcome in ('later proof','cutoff') else [first,second]
                self.assertEqual(reaped,expected)
                retirement=receipt['retirement']
                checks_expected=outcome!='cutoff'
                self.assertEqual(observations,(['wake','peer'] if outcome=='peer late' else
                                               ['wake','peer','prior']) if checks_expected else [])
                self.assertEqual(retirement['wake_eof'],checks_expected and outcome!='wake open')
                self.assertEqual(retirement['peer_eof'],checks_expected and outcome!='peer late')
                if checks_expected and outcome!='clean':
                    self.assertEqual(retirement.get('prior_pins_checked',False),outcome not in ('prior refusal','peer late'))
                self.assertEqual(retirement['all_eligible_echild'],checks_expected and outcome not in ('peer late','later proof'))
                self.assertEqual(child.set_here,outcome!='clean')
                self.assertEqual([row['wait4']['pid'] for row in retirement['adoptees'] if 'wait4' in row],expected)
                self.assertEqual(retirement['quarantine'],outcome!='clean')
                self.assertEqual(retirement['status'],'REFUSED_RETIRED' if outcome=='clean' else 'RETIREMENT_UNCONFIRMED')
                self.assertEqual(retirement['adoptees'][0].get('pin_close_error'),None if outcome=='clean' else repr(close_error))
                self.assertEqual(retirement['adoptees'][1].get('pin_close_error'),repr(second_close) if outcome=='both closes' else None)
                secondary={'both closes':second_close,'later proof':proof_error,'wake open':wake_open,
                           'peer late':ValueError('producer EOF observed late'),'prior refusal':prior_error,
                           'cutoff':ValueError('shared retirement cutoff exhausted')}.get(outcome)
                expected_secondary=['secondary: '+repr(secondary)] if secondary else []
                if outcome=='later proof':
                    expected_secondary.append('secondary: '+repr(ValueError('remaining direct child debt')))
                self.assertEqual(receipt['cleanup'],expected_secondary)
                self.assertEqual(receipt['failure'],'ValueError: original refusal')

    def test_stream_refusal_preserves_independent_retirement_checks(self):
        for failure in ('none','wake cap','peer only','prior only','several','cutoff'):
            with self.subTest(failure=failure), supervisor.ExitStack() as stack:
                now=20
                account=supervisor.Accounting(10,200,8192,dict(interval_ns=100,grace_ns=10,reap_ns=40,lib=None))
                child=supervisor.Custody(account)
                child.pid=account.owner+1
                child.waited=child.set_here=True
                account.receipt['body_wait4']={'returned_ns':20}
                wake_reads,checks=[],[]
                peer_error=BlockingIOError(11,'peer writer remains')
                prior_error=ValueError('prior pin verification failed')
                def wake(fd,size):
                    nonlocal now
                    self.assertEqual((fd,size),(71,4096))
                    wake_reads.append(now)
                    if failure=='cutoff' and len(wake_reads)==16: now=60
                    return b'' if failure in ('none','peer only','prior only') else b'x'
                def peer_recv(size):
                    checks.append('peer')
                    if failure in ('several','peer only'): raise peer_error
                    return b''
                def previous(current,*,before):
                    before()
                    checks.append('prior')
                    if failure in ('several','prior only'): raise prior_error
                socket_peer=types.SimpleNamespace(recv=peer_recv)
                poller=types.SimpleNamespace(register=lambda *args:None,poll=lambda _: [(72,supervisor.select.POLLHUP)])
                stack.enter_context(patch.object(supervisor,'clock',side_effect=lambda:now))
                stack.enter_context(patch.object(supervisor,'_root_view',return_value=[]))
                stack.enter_context(patch.object(supervisor,'_empty_wait',return_value=True))
                stack.enter_context(patch.object(os,'read',side_effect=wake))
                stack.enter_context(patch.object(supervisor.select,'poll',return_value=poller))
                stack.enter_context(patch.object(account,'check_previous',side_effect=previous))
                restore=stack.enter_context(patch.object(supervisor,'_prctl'))
                stack.enter_context(patch.object(supervisor,'_flag',return_value=0))
                receipt=account.latch(ValueError('original refusal')).receipt
                if failure=='none':
                    child.retire(socket_peer,71)
                    restore.assert_called_once()
                else:
                    with self.assertRaises((OSError,ValueError)) as caught:
                        child.retire(socket_peer,71)
                    if failure=='peer only':
                        self.assertIs(caught.exception,peer_error)
                    elif failure=='prior only':
                        self.assertIs(caught.exception,prior_error)
                    else:
                        self.assertEqual(str(caught.exception),'producer drain evidence cap')
                    restore.assert_not_called()
                self.assertEqual(len(wake_reads),1 if failure in ('none','peer only','prior only') else 16)
                self.assertEqual(checks,[] if failure=='cutoff' else ['peer','prior'])
                self.assertEqual(receipt['failure'],'ValueError: original refusal')
                self.assertEqual(receipt['cleanup'],['secondary: '+repr(err) for err in (peer_error,prior_error)]
                                 if failure=='several' else [])
                ret=receipt['retirement']
                self.assertEqual(ret['wake_eof'],failure in ('none','peer only','prior only'))
                self.assertEqual(ret['peer_eof'],failure in ('none','wake cap','prior only'))
                self.assertEqual(ret['all_eligible_echild'],failure!='cutoff')
                if failure!='none':
                    self.assertEqual(ret.get('prior_pins_checked',False),failure in ('wake cap','peer only'))
                self.assertEqual(ret['status'],'REFUSED_RETIRED' if failure=='none' else 'RETIREMENT_UNCONFIRMED')
                self.assertEqual(ret['quarantine'],failure!='none')

    def test_closing_scan_cutoff_guards_pin_proof_and_final_waitid(self):
        inode=os.stat_result((0,1,2,1,0,0,0,0,0,0))
        ns=(inode.st_dev,inode.st_ino)
        uid=1000
        for stage in ('proc.path','fdinfo1.open','fdinfo1.data','fdinfo1.eof','stat1.data','status1.data',
                      'ns/pid','task.open','task.scandir','task.first','task.end','fdinfo2.link',
                      'cancelled','timely','returned at cutoff','returned late'):
            with self.subTest(stage=stage):
                now=110
                cancelled=False
                account=supervisor.Accounting(90,400,8192,dict(interval_ns=80,max_scan_ns=20,max_gap_ns=100,
                    reap_ns=50,uid=uid,gid=uid,pid_ns=ns,user_ns=ns,cancelled=lambda:'during proof' if cancelled else None))
                account.active_scan={'start_ns':100}
                pid,handle=account.owner+1,22
                pin=object.__new__(supervisor.DirectPin)
                pin.pid,pin.handle,pin.proc,pin.birth=pid,handle,21,9
                pin.proc_id=pin.handle_id=[inode.st_dev,inode.st_ino,inode.st_mode]
                child=types.SimpleNamespace(pid=pid,handle=handle,pin=pin)
                terminal=types.SimpleNamespace(si_pid=pid,si_code=os.CLD_EXITED,si_status=0)
                fields=['Z']+['0']*21
                fields[1],fields[19]=str(account.owner),'9'
                lines=[f'Tgid: {pid}',f'NSpid: {pid}','TracerPid: 0',f'Uid: {uid} {uid} {uid} {uid}',
                       f'Gid: {uid} {uid} {uid} {uid}']+[f'{k}: 0' for k in ('CapInh','CapPrm','CapEff','CapAmb')]
                data={'fdinfo':f'Pid: {pid}\nNSpid: {pid}\nflags: 00\n'.encode(),
                      'stat':(f'{pid} (child) '+' '.join(fields)).encode(),'status':'\n'.join(lines).encode()}
                events,counts,opened=[],{},{}
                def event(name):
                    nonlocal now,cancelled
                    events.append((name,now))
                    if name==stage: now=120
                    if name=='fdinfo2.link' and stage=='cancelled': cancelled=True
                    if name=='closing.wait' and stage in ('returned at cutoff','returned late'):
                        now=120 if stage=='returned at cutoff' else 121
                def ready(readers,*args):
                    nonlocal now
                    now=119
                    return readers,[],[]
                def open_file(path,flags,*,dir_fd=None):
                    kind='fdinfo' if path.startswith('/proc/self/fdinfo/') else path
                    self.assertIn(kind,(*data,'task'))
                    counts[kind]=counts.get(kind,0)+1
                    name=kind if kind=='task' else f'{kind}{counts[kind]}'
                    event(name+'.open')
                    fd=100+sum(counts.values())
                    opened[fd]=[kind,name,False]
                    return fd
                def read_file(fd,size):
                    kind,name,consumed=opened[fd]
                    event(name+('.eof' if consumed else '.data'))
                    opened[fd][2]=True
                    return b'' if consumed else data[kind]
                def named_stat(path,**kwargs):
                    event('proc.path' if path.startswith('/proc/') else path)
                    return inode
                def descriptor_stat(fd):
                    event('pinned.fstat')
                    return inode
                def readlink(path):
                    self.assertEqual(path,'/proc/self/fd/'+str(handle))
                    event(f'fdinfo{counts["fdinfo"]}.link')
                    return 'anon_inode:[pidfd]'
                @contextmanager
                def scandir(fd):
                    self.assertEqual(opened[fd][0],'task')
                    event('task.scandir')
                    def entries():
                        event('task.first')
                        yield types.SimpleNamespace(name=str(pid))
                        event('task.end')
                    yield entries()
                waits=[]
                def wait(kind,fd,options):
                    self.assertEqual((kind,fd,options),(os.P_PIDFD,handle,supervisor.OBSERVE))
                    event('closing.wait' if waits else 'identity.wait')
                    waits.append(fd)
                    return terminal
                with supervisor.ExitStack() as fixtures:
                    fixtures.enter_context(patch.object(supervisor,'clock',side_effect=lambda:now))
                    fixtures.enter_context(patch.object(supervisor.select,'select',side_effect=ready))
                    for key,operation in (('open',open_file),('read',read_file),('close',opened.pop),
                                          ('stat',named_stat),('fstat',descriptor_stat),('readlink',readlink),
                                          ('scandir',scandir),('waitid',wait)):
                        fixtures.enter_context(patch.object(os,key,operation))
                    if stage in ('timely','returned at cutoff'):
                        result=supervisor._prove_closing_exit(account,child)
                        self.assertEqual((result['checked_ns'],result['pid'],result['proof']['terminal']),(now,pid,True))
                    else:
                        reason='parent cancellation' if stage=='cancelled' else 'late closing terminal proof'
                        with self.assertRaisesRegex(ValueError,reason): supervisor._prove_closing_exit(account,child)
                self.assertFalse(opened,'a proof descriptor was left open')
                self.assertTrue(all(start<120 for _,start in events),events)
                if stage not in ('cancelled','timely','returned at cutoff','returned late'):
                    self.assertEqual(events[-1][0],stage)
                if stage in ('fdinfo2.link','cancelled'): self.assertEqual(waits,[handle])
                if stage in ('timely','returned at cutoff','returned late'): self.assertEqual(waits,[handle,handle])

    def test_flat_census_preserves_duplication_refusal_during_member_close(self):
        for fail_dup,fail_close in ((True,True),(True,False),(False,True),(False,False)):
            with self.subTest(dup=fail_dup,close=fail_close), tempfile.TemporaryDirectory() as directory:
                account = supervisor.Accounting(10,1000,8*supervisor.PAGESIZE,dict(
                    interval_ns=100,max_scan_ns=100,max_gap_ns=100,cancelled=lambda:None))
                account.receipt['fork_begin_ns'] = 10
                owner = account.owner
                child, leaf = owner+1, owner+2
                root = Path(directory)
                for pid,parent in ((owner,0),(child,owner),(leaf,child)):
                    task = root/str(pid)/'task'/str(pid)
                    task.mkdir(parents=True)
                    (task/'children').write_text(str(child) if pid==owner else '')
                    fields = ['S']+['0']*21
                    fields[1], fields[19], fields[21] = str(parent),'20','1'
                    (root/str(pid)/'stat').write_text(f'{pid} (member) '+' '.join(fields))
                child_edges = root/str(child)/'task'/str(child)/'children'
                leaf_path = '/proc/'+str(leaf)
                real_open, real_close, real_dup, real_scandir = os.open, os.close, os.dup, os.scandir
                dup_error, close_error = OSError(24,'duplicate member'), OSError(5,'close member')
                owned, events = {}, []
                now = [47]

                def scandir(path):
                    if path=='/proc':
                        # The new leaf appears between the rooted and flat observations.
                        child_edges.write_text(str(leaf))
                        return real_scandir(root)
                    return real_scandir(path)

                def open_proc(path,flags,*,dir_fd=None):
                    target = root/path[6:] if path.startswith('/proc/') else path
                    fd = real_open(target,flags,dir_fd=dir_fd)
                    if path==leaf_path and not events:
                        owned[fd]='member'
                        events.append('open member')
                    return fd

                def dup(fd):
                    if owned.get(fd)!='member':
                        return real_dup(fd)
                    events.append('dup member')
                    if fail_dup: raise dup_error
                    pin = real_dup(fd)
                    owned[pin]='pin'
                    return pin

                def close(fd):
                    name = owned.pop(fd,None)
                    real_close(fd)
                    if name is not None:
                        events.append('close '+name)
                    if name=='member':
                        now[0] += 1
                        if fail_close: raise close_error

                with patch.object(os,'open',side_effect=open_proc), patch.object(os,'scandir',side_effect=scandir), \
                     patch.object(os,'dup',side_effect=dup), patch.object(os,'close',side_effect=close), \
                     patch.object(supervisor,'clock',side_effect=lambda:now[0]), \
                     patch.object(time,'clock_gettime_ns',return_value=0):
                    try:
                        if fail_dup or fail_close:
                            with self.assertRaises(OSError) as stopped:
                                account.sample('periodic',child)
                            primary = dup_error if fail_dup else close_error
                            self.assertIs(stopped.exception,primary)
                            receipt = account.latch(stopped.exception).receipt
                            self.assertEqual(receipt['failure'],'OSError: '+str(primary))
                            self.assertEqual(receipt['failure_errno'],primary.errno)
                            self.assertEqual(receipt['failure_ns'],47 if fail_dup else 48)
                            scan = receipt['incomplete_scan']
                            self.assertEqual(scan['attempts'][0]['stage'],'independent PPID census')
                            self.assertEqual(scan.get('pin_cleanup_errors',[]),
                                             [dict(pid=leaf,error='OSError',errno=5)] if fail_dup and fail_close else [])
                            self.assertEqual(receipt['preliminary_restarts'],0)
                            self.assertEqual(receipt['samples'],[])
                        else:
                            sample = account.sample('periodic',child)
                            self.assertEqual({r['pid'] for r in sample['members']},{owner,child,leaf})
                            self.assertEqual(account.receipt['preliminary_restarts'],1)
                    finally:
                        supervisor._close_tree(account.previous)
                expected = ['open member','dup member','close member']
                self.assertEqual(events,expected if fail_dup else expected+['close pin'])
                self.assertEqual(owned,{})

    def test_measurement_recovery_requires_verified_cleanup(self):
        for kind in ('leaf','directory gone','field gone','pinned absence','closing'):
            for close_fails in (True,False):
                with self.subTest(kind=kind,close_fails=close_fails), tempfile.TemporaryFile() as source:
                    account = supervisor.Accounting(10,1000,8*supervisor.PAGESIZE,dict(
                        interval_ns=100,max_gap_ns=100,max_scan_ns=100,cancelled=lambda:None))
                    child,leaf = account.owner+1,account.owner+2
                    members = {account.owner:(0,11,False),child:(account.owner,12,False)}
                    account.receipt['fork_begin_ns'] = 10
                    gone = FileNotFoundError(2,'original proc read')
                    transition = supervisor.LeafTransition('pinned leaf departed')
                    terminal = supervisor.ClosingBodyExit(child,12)
                    close_error = OSError(5,'release failed')
                    calls, released = [], []
                    owned = None
                    real_close = os.close

                    def close(fd):
                        nonlocal owned
                        real_close(fd)
                        if fd==owned:
                            owned = None
                            released.append(fd)
                            if close_fails: raise close_error

                    def partial(scan,obs,closing):
                        nonlocal owned
                        scan.obs = obs
                        calls.append(obs)
                        if len(calls)==1:
                            obs.update(stage='pinned member observation',pid=leaf)
                            owned = os.dup(source.fileno())
                            if kind=='closing':
                                # Retained pins unwind after combined's recovery handler.
                                scan.stack.enter_context(scan.scan_fd(leaf,owned))
                                raise terminal
                            if kind=='leaf':
                                with scan.scan_fd(leaf,owned):
                                    raise transition
                            try:
                                if kind=='directory gone':
                                    with scan.scan_fd(leaf,owned):
                                        raise gone
                                with patch.object(os,'open',return_value=owned), patch.object(os,'read',side_effect=gone):
                                    if kind=='pinned absence':
                                        with patch.object(os,'stat',side_effect=FileNotFoundError(2,'absent PID')):
                                            supervisor._absent(leaf,source.fileno())
                                    else:
                                        supervisor._read(source.fileno(),'children',65536)
                            except supervisor.GONE as observed:
                                scan.note_read_failure(leaf,observed)
                            raise transition
                        for pid,info in members.items():
                            scan.remember(pid,source.fileno(),info)
                            obs['members'].append(supervisor._record(pid,info,1))
                        return members

                    with patch.object(supervisor.Measurement,'run',partial), patch.object(os,'close',side_effect=close), \
                         patch.object(supervisor,'clock',return_value=47):
                        try:
                            if close_fails or kind=='closing':
                                accepted = (supervisor.SupervisionError,supervisor.ClosingBodyExit,
                                            supervisor.LeafTransition,FileNotFoundError)
                                with self.assertRaises(accepted) as stopped:
                                    account.sample('periodic',child)
                                if kind=='closing' and not close_fails:
                                    self.assertIs(stopped.exception,terminal)
                                    self.assertIsNone(account.first_failure)
                                else:
                                    expected = transition if kind=='leaf' else terminal if kind=='closing' else gone
                                    if kind=='closing':
                                        self.assertIsInstance(stopped.exception,supervisor.SupervisionError)
                                        self.assertIs(stopped.exception.__cause__,expected)
                                        receipt = stopped.exception.receipt
                                    else:
                                        self.assertIs(stopped.exception,expected)
                                        receipt = account.latch(stopped.exception).receipt
                                    self.assertEqual(receipt['failure'],type(expected).__name__+': '+str(expected))
                                    self.assertEqual(receipt['failure_errno'],getattr(expected,'errno',None))
                                    self.assertEqual(receipt['failure_ns'],47)
                                    self.assertEqual(receipt['incomplete_scan']['attempts'],calls)
                                    if kind in ('field gone','pinned absence'):
                                        self.assertEqual(receipt['cleanup'],['secondary: '+repr(close_error)])
                                    else:
                                        self.assertEqual(receipt['incomplete_scan']['pin_cleanup_errors'],
                                                         [dict(pid=leaf,error='OSError',errno=5)])
                                self.assertEqual(len(calls),1)
                                self.assertEqual(account.receipt['preliminary_restarts'],0)
                                self.assertEqual(account.receipt['samples'],[])
                            else:
                                sample = account.sample('periodic',child)
                                self.assertEqual(account.receipt['samples'],[sample])
                                self.assertEqual(sample['incomplete_measurements'],[calls[0]])
                                self.assertEqual(sample['member_count'],2)
                                self.assertEqual(len(calls),2)
                                self.assertEqual(account.receipt['preliminary_restarts'],1)
                        finally:
                            supervisor._close_tree(account.previous)
                            if owned is not None: real_close(owned)
                    self.assertEqual(len(released),1)

    def assert_census_io_cutoff(self,mode):
        owner=os.getpid()
        kid=owner+1
        run_ns,end_ns=10,20
        real_open,real_read,real_close,real_dup=os.open,os.read,os.close,os.dup
        real_fstat,real_scandir,real_listdir=os.fstat,os.scandir,os.listdir
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            infos={owner:(1,10,False),kid:(owner,11,False)}
            for pid,(ppid,birth,_) in infos.items():
                fields=['S']+['0']*21
                fields[1],fields[19],fields[21]=str(ppid),str(birth),'1'
                proc=root/str(pid)
                task=proc/'task'/str(pid)
                task.mkdir(parents=True)
                row=f'{pid} (fixture) '+' '.join(fields)
                (proc/'stat').write_text(row)
                (task/'stat').write_text(row)
                (task/'children').write_text(str(kid) if pid==owner and mode!='solo' else '')

            def exercise(crossing):
                now=run_ns
                calls=[]
                owned={}
                def observed(operation):
                    nonlocal now
                    calls.append(operation)
                    if len(calls)==crossing: now=end_ns+1
                def open_fd(path,flags,*,dir_fd=None):
                    name=str(path) if dir_fd is None else owned[dir_fd]+'/'+path
                    observed('open '+name)
                    if dir_fd is None:
                        self.assertTrue(name.startswith('/proc/'))
                        path=root/name[6:]
                    fd=real_open(path,flags,dir_fd=dir_fd)
                    owned[fd]=name
                    return fd
                def read(fd,size):
                    observed(('EOF ' if size==1 else 'read ')+owned[fd])
                    return real_read(fd,size)
                def duplicate(fd):
                    observed('dup '+owned[fd])
                    copy=real_dup(fd)
                    owned[copy]=owned[fd]
                    return copy
                def close(fd):
                    del owned[fd]
                    real_close(fd)
                def inode(fd):
                    observed('inode '+owned[fd])
                    return real_fstat(fd)
                def listing(fd):
                    observed('list '+owned[fd])
                    return real_listdir(fd)
                @contextmanager
                def entries(fd):
                    name=owned[fd]
                    observed('scandir '+name)
                    with real_scandir(fd) as source:
                        def walk():
                            while True:
                                observed('next '+name)
                                entry=next(source,None)
                                if entry is None: break
                                yield entry
                        yield walk()
                cfg=dict(interval_ns=100,max_gap_ns=100,max_scan_ns=end_ns-run_ns,cancelled=lambda:None)
                a=supervisor.Accounting(run_ns,1000,supervisor.PAGESIZE*4,cfg)
                a.active_scan={'attempts':[]}
                prior=real_open(root/str(owner),supervisor.DIR)
                owned[prior]='previous/'+str(owner)
                a.previous={owner:(prior,infos[owner])}
                try:
                    with supervisor.ExitStack() as mocks:
                        mocks.enter_context(patch.multiple(os,open=open_fd,read=read,close=close,dup=duplicate,
                            fstat=inode,listdir=listing,scandir=entries))
                        mocks.enter_context(patch.object(supervisor,'clock',side_effect=lambda:now))
                        def measure():
                            if mode=='solo':
                                return a.sample('final-root')
                            def check():
                                supervisor.require(now<=end_ns,'scan duration exceeded')
                            with supervisor.ExitStack() as pins:
                                scan=supervisor.Measurement(a,kid,check,pins)
                                scan.obs=dict(members=[],partial_rss_bytes=0)
                                if mode=='rooted':
                                    self.assertEqual(scan.rooted(),infos)
                                elif mode=='rss':
                                    scan.read_rows({owner:infos[owner]})
                                    self.assertEqual(scan.obs['members'][0]['rss_bytes'],supervisor.PAGESIZE)
                                else:
                                    custody=types.SimpleNamespace(launch_witness=lambda before:before())
                                    self.assertEqual(scan.launch_endpoint(custody,infos[owner],[]),infos)
                                check()
                        if crossing is None:
                            measure()
                        else:
                            with self.assertRaisesRegex(ValueError,'scan duration exceeded'):
                                measure()
                            self.assertFalse(a.receipt['samples'])
                        retained=mode!='solo' or crossing is not None
                        self.assertEqual(a.previous,{owner:(prior,infos[owner])} if retained else {})
                        self.assertEqual(set(owned),{prior} if retained else set())
                finally:
                    for fd in owned: real_close(fd)
                return calls

            timely=exercise(None)
            self.assertTrue(timely)
            for n,operation in enumerate(timely,1):
                with self.subTest(mode=mode,operation=operation,after_call=n):
                    self.assertEqual(exercise(n),timely[:n])

    def test_rooted_child_edges_check_cutoff_at_each_probe(self):
        self.assert_census_io_cutoff('rooted')

    def test_member_rss_checks_cutoff_at_each_probe(self):
        self.assert_census_io_cutoff('rss')

    def test_launch_task_identity_and_children_check_cutoff_at_each_probe(self):
        self.assert_census_io_cutoff('launch')

    def test_final_root_checks_cutoff_before_probe_and_prior_pin_commit(self):
        self.assert_census_io_cutoff('solo')

    def test_solo_preserves_first_refusal_during_directory_cleanup(self):
        pid = os.getpid()
        proc_path = '/proc/'+str(pid)
        names = (str(pid),'task',proc_path)
        real_open, real_close = os.open, os.close
        cases = (('extra TID',names), ('missing leader',names[1:]),
                 ('single close',('task',)), ('multiple closes',names), ('success',()))
        for case, failing in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                tasks = root/'task'
                tasks.mkdir()
                if case!='missing leader':
                    leader = tasks/str(pid)
                    leader.mkdir()
                    (leader/'children').write_bytes(b'')
                if case=='extra TID':
                    (tasks/str(pid+1)).mkdir()
                fields = ['S']+['0']*21
                fields[19], fields[21] = '99','1'
                (root/'stat').write_text(f'{pid} (solo) '+' '.join(fields))
                account = supervisor.Accounting(10,1000,supervisor.PAGESIZE,dict(
                    interval_ns=100,max_gap_ns=100,max_scan_ns=100,cancelled=lambda:None))
                owned, closed = {}, []
                now = [30]
                close_errors = {name:OSError(number,'directory close '+name)
                                for name,number in zip(names,(5,9,16))}

                def open_proc(path,flags,*,dir_fd=None):
                    fd = real_open(root if path==proc_path else path,flags,dir_fd=dir_fd)
                    if flags & os.O_DIRECTORY:
                        owned[fd] = path
                    return fd

                def close(fd):
                    real_close(fd)
                    name = owned.pop(fd,None)
                    if name is not None:
                        closed.append(name)
                    if name in failing:
                        now[0] += 1
                        raise close_errors[name]

                with patch.object(os,'open',side_effect=open_proc), patch.object(os,'close',side_effect=close), \
                     patch.object(supervisor,'clock',side_effect=lambda:now[0]):
                    if case=='success':
                        self.assertEqual(account.final()['rss_bytes'],supervisor.PAGESIZE)
                    else:
                        with self.assertRaises(supervisor.SupervisionError) as stopped:
                            account.final()
                        receipt = stopped.exception.receipt
                        primary = stopped.exception.__cause__
                        if case=='extra TID':
                            self.assertEqual(str(primary),'root-only membership or single-thread assumption failed')
                        elif case=='missing leader':
                            self.assertIsInstance(primary,FileNotFoundError)
                        else:
                            self.assertIs(primary,close_errors[failing[0]])
                        refused_before_close = case in ('extra TID','missing leader')
                        self.assertEqual(receipt['failure'],type(primary).__name__+': '+str(primary))
                        self.assertEqual(receipt['failure_errno'],getattr(primary,'errno',None))
                        self.assertEqual(receipt['failure_ns'],30 if refused_before_close else 31)
                        secondary = failing if refused_before_close else failing[1:]
                        self.assertEqual(receipt['incomplete_scan'].get('pin_cleanup_errors',[]),
                                         [dict(pid=pid,error='OSError',errno=close_errors[name].errno)
                                          for name in secondary])
                        self.assertEqual(receipt['samples'],[])
                self.assertEqual(owned,{})
                self.assertEqual(closed,list(names[1:] if case=='missing leader' else names))

    def test_proc_read_keeps_first_refusal_and_records_close_error(self):
        for case in ('first read','second read','cap','close only','read only','success'):
            with self.subTest(case=case):
                account = supervisor.Accounting(10,1000,8192,dict(interval_ns=100))
                read_error = OSError(5,'proc read failed')
                close_error = OSError(9,'proc close failed')
                reads = {'first read':[read_error], 'second read':[b'a',read_error],
                         'cap':[b'ab'], 'read only':[read_error]}.get(case,[b'a',b''])
                now = [47]
                def close(fd):
                    now[0] = 48
                    if case not in ('read only','success'):
                        raise close_error
                with patch.object(os,'open',return_value=51), patch.object(os,'read',side_effect=reads), \
                     patch.object(os,'close',side_effect=close) as close_fd, \
                     patch.object(supervisor,'clock',side_effect=lambda:now[0]):
                    if case=='success':
                        self.assertEqual(supervisor._read(50,'stat',1),b'a')
                    else:
                        with self.assertRaises((ValueError,OSError)) as caught:
                            supervisor._read(50,'stat',1)
                        primary = caught.exception
                        if case=='cap':
                            self.assertEqual(str(primary),'procfs field cap')
                        else:
                            self.assertIs(primary,close_error if case=='close only' else read_error)
                        receipt = account.latch(primary).receipt
                        self.assertEqual(receipt['failure'],type(primary).__name__+': '+str(primary))
                        self.assertEqual(receipt['failure_errno'],getattr(primary,'errno',None))
                        self.assertEqual(receipt['failure_ns'],48 if case=='close only' else 47)
                        self.assertEqual(receipt['cleanup'],['secondary: '+repr(close_error)]
                                         if case in ('first read','second read','cap') else [])
                    close_fd.assert_called_once_with(51)

    def test_launch_witness_observes_census_cutoff_between_probes(self):
        import contextlib
        infos={1:(0,10,False),2:(1,11,False)}
        steps=['pin','waitid']+[f'{op} {pid}' for pid in (2,0) for op in ('scheduler','nice','cpu','limit')]
        steps+=['fd list','fd 0','fd 1','fd 2','fd 7','fdinfo open','fdinfo read','fdinfo EOF']
        for crossing in [None,*steps]:
            with self.subTest(crossing=crossing), supervisor.ExitStack() as stack:
                now=10
                calls=[]
                def check():
                    supervisor.require(now<20,'launch census cutoff')
                def probe(name,value):
                    nonlocal now
                    self.assertLess(now,20,'started another witness probe after cutoff')
                    calls.append(name)
                    if crossing==name: now=20
                    return value
                def proof(account,before=None):
                    supervisor._checked_probe(before,probe,'pin',None)
                    supervisor._checked_probe(before,probe,'waitid',None)
                    return dict(terminal=False,pidfd_dev=1,pidfd_ino=33)
                def fd_stat(path):
                    fd=int(path.rsplit('/',1)[1])
                    if fd in (0,1,2):
                        result=types.SimpleNamespace(st_mode=supervisor.stat.S_IFCHR,st_rdev=os.makedev(1,3))
                    else:
                        result=types.SimpleNamespace(st_dev=7,st_ino=80,st_mode=supervisor.stat.S_IFREG)
                    return probe(f'fd {fd}',result)
                def open_fd(path,flags,*,dir_fd):
                    if path=='task': return dir_fd+10
                    if path in ('1','2'): return dir_fd+10
                    self.assertEqual((path,dir_fd),('/proc/2/fdinfo/7',None))
                    return probe('fdinfo open',50)
                def read_fd(fd,size):
                    self.assertEqual(fd,50)
                    if size==1: return probe('fdinfo EOF',b'')
                    return probe('fdinfo read',f'flags: {os.O_CLOEXEC:o}\n'.encode())
                pinned_read=supervisor._read
                def read(fd,path,cap,before=None):
                    if path=='children': return {31:b'2',32:b''}[fd]
                    return pinned_read(fd,path,cap,before)
                cfg=dict(child_fds={7:[7,80,supervisor.stat.S_IFREG]},nice=0,cpu=[1],as_limit=(3,3))
                a=types.SimpleNamespace(owner=1,cfg=cfg,previous={pid:(pid+10,info) for pid,info in infos.items()})
                child=supervisor.Custody(a)
                child.pid,child.handle,child.launch_state=2,33,'checking hello'
                child.pin=types.SimpleNamespace(handle=33,proof=proof)
                scan=supervisor.Measurement(a,2,check,stack)
                scan.obs={}
                stack.enter_context(patch.object(scan,'open_info',side_effect=lambda pid:a.previous[pid]))
                stack.enter_context(patch.multiple(os,open=open_fd,close=lambda fd:None,read=read_fd,stat=fd_stat,
                    fstat=lambda fd:types.SimpleNamespace(st_dev=3,st_ino=fd),
                    scandir=lambda fd:contextlib.nullcontext([types.SimpleNamespace(name=str(fd-20))]),
                    sched_getscheduler=lambda pid:probe(f'scheduler {pid}',os.SCHED_OTHER),
                    getpriority=lambda kind,pid:probe(f'nice {pid}',0),sched_getaffinity=lambda pid:probe(f'cpu {pid}',{1}),
                    listdir=lambda path:probe('fd list',['0','1','2','7'])))
                stack.enter_context(patch.object(supervisor.resource,'prlimit',side_effect=lambda pid,kind:probe(f'limit {pid}',(3,3))))
                stack.enter_context(patch.multiple(supervisor,_read=read,_stat=lambda fd,pid,before=None:(infos[pid],None)))
                endpoints=[]
                if crossing is None:
                    self.assertEqual(scan.launch_endpoint(child,infos[1],endpoints),infos)
                    self.assertEqual(endpoints[0]['pidfd']['proof']['private_fds'],[7])
                    self.assertEqual(calls,steps)
                else:
                    with self.assertRaisesRegex(ValueError,'launch census cutoff'):
                        scan.launch_endpoint(child,infos[1],endpoints)
                    self.assertNotIn('pidfd',endpoints[0])
                    self.assertEqual(calls,steps[:steps.index(crossing)+1])

    def test_closed_launch_keeps_first_refusal_when_closing_directories(self):
        from contextlib import nullcontext
        root_info, child_info = (0,10,False), (1,11,False)
        for case in ('extra TID','child edge','close only','success'):
            with self.subTest(case=case):
                account = supervisor.Accounting(10,1000,8192,dict(interval_ns=100))
                account.owner = 1
                account.previous = {1:(81,root_info),2:(82,child_info)}
                account.active_scan = {'attempts':[]}
                closed = []
                close_errors = {fd:OSError(code,'close '+str(fd)) for fd,code in ((11,5),(21,9),(31,16))}
                def close(fd):
                    closed.append(fd)
                    if case!='success' and fd in close_errors:
                        raise close_errors[fd]
                def entries(tasks):
                    tids = ([1,3] if case=='extra TID' else [1]) if tasks==21 else [2]
                    return nullcontext([types.SimpleNamespace(name=str(tid)) for tid in tids])
                children = [b'' if case=='child edge' else b'2',b'']
                with supervisor.ExitStack() as stack:
                    scan = supervisor.Measurement(account,2,lambda:None,stack)
                    scan.obs = {}
                    account.active_scan['attempts'].append(scan.obs)
                    stack.enter_context(patch.object(scan,'open_info',side_effect=[(11,root_info),(12,child_info)]))
                    stack.enter_context(patch.object(os,'open',side_effect=[21,31,22,32]))
                    stack.enter_context(patch.object(os,'fstat',return_value=types.SimpleNamespace(st_dev=3,st_ino=4)))
                    stack.enter_context(patch.object(os,'scandir',side_effect=entries))
                    stack.enter_context(patch.object(supervisor,'_stat',side_effect=[(root_info,None),(child_info,None)]))
                    stack.enter_context(patch.object(supervisor,'_read',side_effect=children))
                    stack.enter_context(patch.object(os,'close',side_effect=close))
                    custody = types.SimpleNamespace(launch_witness=lambda before=None:{'ino':1})
                    if case=='success':
                        self.assertEqual(scan.launch_endpoint(custody,root_info,[]),{1:root_info,2:child_info})
                        self.assertEqual(closed,[31,21,11,32,22,12])
                        continue
                    with self.assertRaises((OSError,ValueError)) as caught:
                        scan.launch_endpoint(custody,root_info,[])
                if case=='close only':
                    self.assertIs(caught.exception,close_errors[31])
                else:
                    reason = 'extra or incorrect closed launch TID' if case=='extra TID' else 'unexpected closed launch child edge'
                    self.assertEqual(str(caught.exception),reason)
                receipt = account.latch(caught.exception).receipt
                self.assertEqual(receipt['failure'],type(caught.exception).__name__+': '+str(caught.exception))
                self.assertEqual(closed,[21,11] if case=='extra TID' else [31,21,11])
                secondary = closed[1:] if case=='close only' else closed
                self.assertEqual(receipt['incomplete_scan']['pin_cleanup_errors'],
                                 [dict(pid=1,error='OSError',errno=close_errors[fd].errno) for fd in secondary])

    def test_rooted_census_preserves_refusal_when_closing_member(self):
        from contextlib import nullcontext
        root_info = (0,11,False)
        child_info = (1,12,False)
        for case in ('parent edge','children read','TID close','member close'):
            with self.subTest(case=case):
                account = supervisor.Accounting(10,1000,8192,dict(interval_ns=100))
                account.owner = 1
                account.previous = {1:(41,root_info),2:(42,child_info)}
                account.active_scan = {'attempts':[]}
                read_error = OSError(5,'children read failed')
                close_errors = {fd:OSError(9,'close '+str(fd)) for fd in (11,12,21,31)}
                fail_fds = {'parent edge':(12,), 'children read':(31,21,11),
                            'TID close':(31,21,11), 'member close':(11,)}[case]
                closed = []
                now = [47]
                def close(fd):
                    closed.append(fd)
                    if fd in fail_fds:
                        now[0] += 1
                        raise close_errors[fd]
                def children(*unused):
                    if case=='children read': raise read_error
                    return b'2' if case=='parent edge' else b''
                with supervisor.ExitStack() as fixtures:
                    scan = supervisor.Measurement(account,2,lambda:None,fixtures)
                    scan.obs = {}
                    account.active_scan['attempts'].append(scan.obs)
                    fixtures.enter_context(patch.object(scan,'open_info',side_effect=[(11,root_info),(12,(3,12,False))]))
                    fixtures.enter_context(patch.object(os,'open',side_effect=[21,31]))
                    fixtures.enter_context(patch.object(os,'scandir',return_value=nullcontext([types.SimpleNamespace(name='1')])))
                    fixtures.enter_context(patch.object(supervisor,'_read',side_effect=children))
                    fixtures.enter_context(patch.object(supervisor,'clock',side_effect=lambda:now[0]))
                    fixtures.enter_context(patch.object(os,'close',side_effect=close))
                    with self.assertRaises((ValueError,OSError)) as caught:
                        scan.rooted()
                receipt = account.latch(caught.exception).receipt
                if case=='parent edge':
                    self.assertEqual(receipt['failure'],'ValueError: changed rooted parent edge')
                    self.assertEqual(receipt['failure_ns'],47)
                    self.assertIsNone(receipt['failure_errno'])
                else:
                    primary = read_error if case=='children read' else close_errors[fail_fds[0]]
                    self.assertIs(caught.exception,primary)
                    self.assertEqual(receipt['failure_errno'],primary.errno)
                self.assertEqual(closed,[31,21,11,12] if case=='parent edge' else [31,21,11])
                secondary = fail_fds if case in ('parent edge','children read') else fail_fds[1:]
                self.assertEqual(receipt['incomplete_scan'].get('pin_cleanup_errors',[]),
                                 [dict(pid=2 if case=='parent edge' else 1,error='OSError',errno=9)
                                  for _ in secondary])

    def test_terminal_task_directory_cleanup_preserves_census_and_pin_proof(self):
        real_open, real_close = os.open, os.close
        for route in ('census','pin proof','retirement'):
            for fault in ('both','close only','success'):
                with self.subTest(route=route,fault=fault), tempfile.TemporaryDirectory() as directory:
                    account = supervisor.Accounting(10,1000,8192,dict(interval_ns=100,pid_ns=(3,4)))
                    pid = account.owner+1
                    info = (account.owner,91,True)
                    (Path(directory)/'task'/str(pid)).mkdir(parents=True)
                    now = [47]
                    held = set()
                    closed = []
                    refused = ValueError('terminal task walk cancelled')
                    close_error = OSError(5,'task directory close')

                    def check():
                        if held and fault=='both':
                            raise refused
                    def open_tasks(path,flags,*,dir_fd=None):
                        self.assertEqual(path,'task')
                        fd = real_open(path,flags,dir_fd=dir_fd)
                        held.add(fd)
                        return fd
                    def close_tasks(fd):
                        held.remove(fd)
                        real_close(fd)
                        closed.append(fd)
                        now[0] += 1
                        if fault!='success': raise close_error

                    obs = dict(stage='member RSS',members=[],partial_rss_bytes=0)
                    if route!='pin proof':
                        account.active_scan = dict(attempts=[obs])
                    if route=='retirement':
                        prior = account.latch(ValueError('publisher already refused')).receipt
                    with supervisor.ExitStack() as stack:
                        procfd = real_open(directory,supervisor.DIR)
                        stack.callback(real_close,procfd)
                        handle = os.dup(procfd)
                        stack.callback(real_close,handle)
                        stack.enter_context(patch.object(supervisor,'_stat',return_value=(info,0)))
                        stack.enter_context(patch.object(supervisor,'clock',side_effect=lambda:now[0]))
                        stack.enter_context(patch.object(os,'open',side_effect=open_tasks))
                        stack.enter_context(patch.object(os,'close',side_effect=close_tasks))
                        if route=='census':
                            account.previous[pid] = procfd,info
                            scan = supervisor.Measurement(account,pid,check,stack)
                            scan.obs = obs
                            def run(): return scan.read_rows({pid:info})
                        else:
                            pin = supervisor.DirectPin(pid,procfd,handle)
                            stack.enter_context(patch.object(os,'stat',return_value=os.fstat(procfd)))
                            stack.enter_context(patch.object(supervisor,'_actor'))
                            stack.enter_context(patch.object(supervisor,'_pidfd_name'))
                            status = types.SimpleNamespace(si_pid=pid,si_code=os.CLD_EXITED)
                            stack.enter_context(patch.object(os,'waitid',return_value=status))
                            prove = pin.retirement_proof if route=='retirement' else pin.proof
                            def run(): return prove(account,check)
                        if fault=='success':
                            result = run()
                            if route=='census':
                                self.assertEqual([row['pid'] for row in obs['members']],[pid])
                            else:
                                self.assertTrue(result['terminal'])
                            self.assertEqual(account.receipt['cleanup'],[])
                        else:
                            with self.assertRaises((ValueError,OSError)) as stopped:
                                run()
                            primary = refused if fault=='both' else close_error
                            self.assertIs(stopped.exception,primary)
                            if route=='retirement':
                                self.assertEqual(prior['failure'],'ValueError: publisher already refused')
                                self.assertNotIn('pin_cleanup_errors',prior['incomplete_scan'])
                            else:
                                receipt = account.latch(primary).receipt
                                self.assertEqual(receipt['failure'],type(primary).__name__+': '+str(primary))
                                self.assertEqual(receipt['failure_errno'],getattr(primary,'errno',None))
                                self.assertEqual(receipt['failure_ns'],47 if fault=='both' else 48)
                            if route=='census':
                                self.assertEqual(receipt['incomplete_scan'].get('pin_cleanup_errors',[]),
                                                 [dict(pid=pid,error='OSError',errno=5)] if fault=='both' else [])
                            secondary = ['secondary: '+repr(close_error)] if route!='census' and fault=='both' else []
                            self.assertEqual(account.receipt['cleanup'],secondary)
                    self.assertEqual(held,set())
                    self.assertEqual(len(closed),1)

    @contextmanager
    def publisher_proc_close(self, account, close_error):
        real_open, real_close = os.open, os.close
        opened, closed = [], []
        now = [47]
        def open_proc(path,flags):
            self.assertEqual((path,flags),('/proc/'+str(account.owner),supervisor.DIR))
            fd = real_open(path,flags)
            opened.append(fd)
            return fd
        def close_proc(fd):
            closed.append(fd)
            real_close(fd)
            now[0] += 1
            if close_error is not None: raise close_error
        with patch.object(os,'open',side_effect=open_proc), patch.object(os,'close',side_effect=close_proc), \
             patch.object(supervisor,'clock',side_effect=lambda:now[0]):
            yield
        self.assertEqual(len(opened),1)
        self.assertEqual(closed,opened)

    def test_publisher_root_view_preserves_refusal_during_proc_close(self):
        identity = (1,91,False)
        mask = sum(1<<(int(sig)-1) for sig in supervisor.CANCEL_SIGNALS)
        reason = 'unaccounted signal handler or missing cancellation handler'
        for route in ('no scan','scan','retirement'):
            for invalid,close_fails in ((True,True),(False,True),(True,False),(False,False)):
                with self.subTest(route=route,invalid=invalid,close_fails=close_fails):
                    account = supervisor.Accounting(10,1000,8192,dict(interval_ns=100,lib=None,root_identity=identity))
                    child = supervisor.Custody(account)
                    child.pid = account.owner+1
                    if route!='no scan':
                        account.active_scan = dict(attempts=[])
                    close_error = OSError(5,'publisher proc close') if close_fails else None
                    fields = {b'SigCgt':b'0' if invalid else format(mask,'x').encode()}
                    with self.publisher_proc_close(account,close_error), \
                         patch.object(os,'listdir',return_value=[str(account.owner)]), \
                         patch.object(supervisor,'_wait_disposition'), patch.object(supervisor,'_flag',return_value=1), \
                         patch.object(supervisor,'_actor',return_value=fields), \
                         patch.object(supervisor,'_stat',return_value=(identity,None)), \
                         patch.object(supervisor,'_read',return_value=str(child.pid).encode()), \
                         patch.object(os,'wait4',return_value=(0,0,None)) as wait:
                        if route=='retirement':
                            account.latch(ValueError('prior scan refusal'))
                        # reap supplies the same deadline callback in an ordinary check and in retirement.
                        def run():
                            return supervisor._root_view(account) if route=='no scan' else child.reap(100)
                        if invalid or close_fails:
                            with self.assertRaises((ValueError,OSError)) as stopped:
                                run()
                            primary = stopped.exception
                            if invalid:
                                self.assertEqual(str(primary),reason)
                                self.assertEqual(primary.refused_ns,47)
                            else:
                                self.assertIs(primary,close_error)
                            receipt = account.latch(primary).receipt
                            if route=='retirement':
                                self.assertEqual(receipt['failure'],'ValueError: prior scan refusal')
                                self.assertEqual(receipt['failure_ns'],47)
                            else:
                                self.assertEqual(receipt['failure'],type(primary).__name__+': '+str(primary))
                                self.assertEqual(receipt['failure_errno'],getattr(primary,'errno',None))
                                self.assertEqual(receipt['failure_ns'],47 if invalid else 48)
                            wait.assert_not_called()
                        elif route=='no scan':
                            self.assertEqual(run(),[child.pid])
                        else:
                            self.assertFalse(run())
                            wait.assert_called_once()
                        secondary = invalid and close_fails
                        self.assertEqual(account.receipt['cleanup'],['secondary: '+repr(close_error)]
                                         if secondary and route!='scan' else [])
                        if route!='no scan':
                            self.assertEqual(account.active_scan.get('pin_cleanup_errors',[]),
                                             [dict(pid=account.owner,error='OSError',errno=5)]
                                             if secondary and route=='scan' else [])

    def test_publisher_setup_preserves_namespace_refusal_during_proc_close(self):
        import namespace_boundary
        identity = (1,91,False)
        namespaces = {'pid':(3,4),'user':(3,5)}
        reason = 'no independent namespace binding'
        def fstatfs(_fd,out):
            supervisor.ctypes.cast(out,supervisor.ctypes.POINTER(supervisor.ctypes.c_long))[0] = 0x9fa0
            return 0
        def fdstat(fd):
            return types.SimpleNamespace(st_dev=1,st_ino=fd,st_mode=supervisor.stat.S_IFIFO)
        for invalid,close_fails in ((True,True),(False,True),(True,False),(False,False)):
            with self.subTest(invalid=invalid,close_fails=close_fails):
                account = supervisor.Accounting(10,1000,8192,dict(interval_ns=100,parent_only_fds=(),
                    grace_ns=10,reap_ns=50))
                account.receipt['samples'].append(dict(members=[dict(ppid=1,start_ticks=91)]))
                close_error = OSError(5,'entry proc close') if close_fails else None
                with self.publisher_proc_close(account,close_error), supervisor.ExitStack() as stack:
                    stack.enter_context(patch.multiple(os,geteuid=lambda:1000,getegid=lambda:1000,
                        getresuid=lambda:(1000,)*3,getresgid=lambda:(1000,)*3,
                        readlink=lambda _:'%d/task/%d'%(account.owner,account.owner),
                        fstat=fdstat,sched_getaffinity=lambda _:{0},getpriority=lambda *_:0))
                    stack.enter_context(patch.multiple(supervisor,
                        _libc=lambda:types.SimpleNamespace(fstatfs=fstatfs),_stat=lambda *_:(identity,None),
                        _namespace=lambda _,name:namespaces[name],_root_view=lambda *a,**k:[],
                        _empty_wait=lambda:True,_flag=lambda _:0,_scheduler=lambda *_:None,
                        _open_fds=lambda:{0,1,2},_null=lambda _:True))
                    stack.enter_context(patch.object(namespace_boundary,'_EXPECTED',None))
                    namespace_check = stack.enter_context(patch.object(namespace_boundary,'check',
                        side_effect=namespace_boundary.check if invalid else None,return_value=True))
                    stack.enter_context(patch.multiple(supervisor.resource,getrusage=lambda _:(0,),
                        getrlimit=lambda _:(1<<20,1<<20)))
                    stack.enter_context(patch.multiple(signal,pthread_sigmask=lambda *_:set(),
                        getsignal=lambda _:lambda *_:None))
                    stack.enter_context(patch.object(supervisor.fcntl,'fcntl',
                        side_effect=lambda fd,_:os.O_RDONLY if fd==0 else os.O_WRONLY))
                    if invalid or close_fails:
                        with self.assertRaises(RuntimeError if invalid else OSError) as stopped:
                            supervisor._setup(account)
                        primary = stopped.exception
                        if invalid:
                            self.assertEqual(str(primary),reason)
                        else:
                            self.assertIs(primary,close_error)
                        receipt = account.latch(primary).receipt
                        self.assertEqual(receipt['failure'],type(primary).__name__+': '+str(primary))
                        self.assertEqual(receipt['failure_errno'],getattr(primary,'errno',None))
                        self.assertEqual(receipt['failure_ns'],47 if invalid else 48)
                        self.assertEqual(receipt['cleanup'],['secondary: '+repr(close_error)]
                                         if invalid and close_fails else [])
                        self.assertIsNone(receipt['incomplete_scan'])
                        supervisor.Custody(account).retire(None,None)
                        self.assertEqual(receipt['retirement']['status'],'NO_LAUNCH')
                        self.assertNotIn('entry_custody',receipt)
                    else:
                        supervisor._setup(account)
                        self.assertEqual(account.receipt['entry_custody']['pid_ns'],namespaces['pid'])
                        self.assertEqual(account.receipt['cleanup'],[])
                    namespace_check.assert_called_once_with(namespaces['pid'])

    def test_open_info_checks_each_identity_probe_and_releases_late_directory(self):
        pid,pinned,fresh,stat_fd=37,51,52,53
        info=(1,32,False)
        fields=['0']*22
        fields[0],fields[1],fields[19]='S','1','32'
        raw=(f'{pid} (reader) '+' '.join(fields)).encode()
        for known in (False,True):
            stages=['directory']+(['old inode','fresh inode'] if known else [])+['stat open','data','EOF']
            for crossing in [None,*stages]:
                with self.subTest(known=known,crossing=crossing), supervisor.ExitStack() as stack:
                    now=10
                    calls,closed=[],[]
                    refusal=ValueError('identity scan cutoff')
                    account=supervisor.Accounting(10,1000,8192,dict(interval_ns=100))
                    if known: account.previous[pid]=pinned,info
                    account.active_scan={'attempts':[]}
                    def check():
                        if now>20: raise refusal
                    def record(stage):
                        nonlocal now
                        calls.append(stage)
                        if stage==crossing: now=21
                    def open_fd(path,flags,*,dir_fd=None):
                        if dir_fd is None:
                            self.assertEqual(path,f'/proc/{pid}')
                            record('directory')
                            return fresh
                        self.assertEqual((dir_fd,path),(fresh,'stat'))
                        record('stat open')
                        return stat_fd
                    def inode(fd):
                        record({pinned:'old inode',fresh:'fresh inode'}[fd])
                        return types.SimpleNamespace(st_dev=3,st_ino=101)
                    def read(fd,size):
                        self.assertEqual(fd,stat_fd)
                        record('EOF' if size==1 else 'data')
                        return b'' if size==1 else raw
                    def close(fd):
                        closed.append(fd)
                        if fd==fresh and crossing=='directory':
                            raise OSError(5,'fresh directory close')
                    scan=supervisor.Measurement(account,1,check,stack)
                    stack.enter_context(patch.object(os,'open',side_effect=open_fd))
                    stack.enter_context(patch.object(os,'fstat',side_effect=inode))
                    stack.enter_context(patch.object(os,'read',side_effect=read))
                    stack.enter_context(patch.object(os,'close',side_effect=close))
                    stack.enter_context(patch.object(supervisor,'clock',side_effect=lambda:now))
                    if crossing is None:
                        self.assertEqual(scan.open_info(pid),(fresh,info))
                        self.assertEqual((calls,closed),(stages,[stat_fd]))
                        continue
                    with self.assertRaises(ValueError) as caught:
                        scan.open_info(pid)
                    self.assertIs(caught.exception,refusal)
                    self.assertEqual(calls,stages[:stages.index(crossing)+1])
                    self.assertEqual(closed,([stat_fd] if 'stat open' in calls else [])+[fresh])
                    receipt=account.latch(refusal).receipt
                    self.assertEqual(receipt['failure_ns'],21)
                    self.assertEqual(receipt['incomplete_scan'].get('pin_cleanup_errors',[]),
                                     [dict(pid=pid,error='OSError',errno=5)] if crossing=='directory' else [])

    def test_fresh_proc_close_failure_preserves_identity_refusal(self):
        pid, pinned, fresh = 37, 51, 52
        account = supervisor.Accounting(10,1000,8192,dict(interval_ns=100))
        account.previous[pid] = (pinned,(1,32,False))
        obs = {'stage':'rooted discovery','pid':pid}
        account.active_scan = {'attempts':[obs]}
        inodes = {pinned:types.SimpleNamespace(st_dev=3,st_ino=100),
                  fresh:types.SimpleNamespace(st_dev=3,st_ino=101)}
        with supervisor.ExitStack() as stack:
            scan = supervisor.Measurement(account,1,lambda:None,stack)
            scan.obs = obs
            with patch.object(os,'open',return_value=fresh), patch.object(os,'fstat',side_effect=inodes.__getitem__), \
                 patch.object(os,'close',side_effect=OSError(5,'close failed')) as close_fd, \
                 patch.object(supervisor,'clock',return_value=47):
                with self.assertRaises((ValueError,OSError)) as caught:
                    scan.open_info(pid)
            close_fd.assert_called_once_with(fresh)
        refusal = account.latch(caught.exception).receipt
        self.assertEqual(refusal['failure'],'ValueError: detected numeric PID reuse: 37')
        self.assertEqual(refusal['failure_ns'],47)
        self.assertIsNone(refusal['failure_errno'])
        self.assertEqual(obs['identity_conflict'],dict(pid=pid,previous_inode=(3,100),observed_inode=(3,101)))
        self.assertEqual(refusal['incomplete_scan']['pin_cleanup_errors'],[dict(pid=pid,error='OSError',errno=5)])

    def test_scan_pin_close_preserves_census_refusal(self):
        for census_error in (ValueError('census refused'), None):
            with self.subTest(census_error=census_error):
                account = supervisor.Accounting(10,500,8192,dict(interval_ns=100))
                account.active_scan = {'attempts':[]}
                first_close = OSError(9,'second pin close')
                last_close = OSError(5,'first pin close')
                closed = []
                def run(scan, obs, closing):
                    members = {1:(0,10,False), 2:(1,11,False)}
                    for pid, info in members.items():
                        scan.remember(pid,pid,info)
                    if census_error is not None:
                        raise census_error
                    return members
                def close(fd):
                    closed.append(fd)
                    if fd == 102:
                        raise first_close
                    if fd == 101:
                        raise last_close
                with patch.object(supervisor.Measurement,'run',run), \
                     patch.object(os,'dup',side_effect=[101,102,201,202]), patch.object(os,'close',side_effect=close):
                    with self.assertRaises((OSError,ValueError)) as caught:
                        supervisor.Accounting.combined(account,2,lambda:None,False)
                    self.assertIs(caught.exception,census_error if census_error is not None else first_close)
                    self.assertEqual(closed,[102,101])
                    errors = account.active_scan['pin_cleanup_errors']
                    self.assertEqual([(row['pid'],row['errno']) for row in errors],
                                     [(2,9),(1,5)] if census_error is not None else [(1,5)])
                    supervisor._close_tree(account.previous)
                    self.assertEqual(closed,[102,101] if census_error is not None else [102,101,201,202])

    def test_visible_proc_receipt_preserves_validation_and_each_close_error(self):
        from io import BytesIO
        first,again=51,52
        cases=(('restricted',(first,),False),('restricted',(),False),('changed',(again,first),False),
               ('changed',(again,first),True),('changed',(),False),('valid',(again,first),False),
               ('valid',(again,),False),('valid',(first,),False),('valid',(),False))
        for view,failures,clock_fails in cases:
            with self.subTest(view=view,failures=failures,clock_fails=clock_fails):
                account=supervisor.Accounting(10,1000,8192,dict(interval_ns=100,grace_ns=10,reap_ns=50))
                errors={fd:OSError(5,'mount fd '+str(fd)) for fd in failures}
                now=47
                clock_error=OSError(5,'refusal clock unavailable')
                def timestamp():
                    if clock_fails:
                        raise clock_error
                    return now
                def contents(path,mode):
                    if path=='/proc/self/mountinfo':
                        option=b',subset=pid' if view=='restricted' else b''
                        return BytesIO(b'42 1 0:1 / /proc rw - proc proc rw'+option+b'\n')
                    self.assertIn(path,[f'/proc/self/fdinfo/{first}',f'/proc/self/fdinfo/{again}'])
                    mount=b'43' if path==f'/proc/self/fdinfo/{again}' and view=='changed' else b'42'
                    return BytesIO(b'mnt_id:\t'+mount+b'\n')
                def close(fd):
                    nonlocal now
                    now+=1
                    if fd in errors:
                        raise errors[fd]
                inode=types.SimpleNamespace(st_dev=1,st_ino=2)
                with patch.object(os,'readlink',return_value=str(os.getpid())), \
                     patch.object(os,'open',side_effect=[first,again]), patch('builtins.open',side_effect=contents), \
                     patch.object(os,'fstat',return_value=inode), patch.object(os,'close',side_effect=close) as closed, \
                     patch.object(time,'monotonic_ns',side_effect=timestamp) as mount_clock, \
                     patch.object(supervisor,'clock',side_effect=timestamp) as latch_clock:
                    if view=='valid' and not failures:
                        supervisor._visibility()
                        self.assertEqual(account.receipt['cleanup'],[])
                    else:
                        with self.assertRaises(OSError if view=='valid' else ValueError) as caught:
                            supervisor._visibility()
                        primary=caught.exception
                        if view=='valid':
                            self.assertIs(primary,errors[failures[0]])
                            secondaries=failures[1:]
                        else:
                            reason=('restricted procfs visibility' if view=='restricted'
                                    else 'visible procfs changed during verification')
                            self.assertEqual(str(primary),reason)
                            secondaries=failures
                        receipt=account.latch(primary).receipt
                        self.assertEqual(receipt['failure'],type(primary).__name__+': '+str(primary))
                        self.assertEqual(receipt['failure_errno'],getattr(primary,'errno',None))
                        cleanup=['secondary: '+repr(errors[fd]) for fd in secondaries]
                        if clock_fails:
                            self.assertIsNone(receipt['failure_ns'])
                            self.assertIsNone(receipt['since_last_complete_end_ns'])
                            supervisor.Custody(account).retire(None,None)
                            self.assertEqual(receipt['retirement']['status'],'NO_LAUNCH')
                            self.assertIsNone(receipt['retirement']['grace_ns'])
                            self.assertIsNone(receipt['retirement']['cutoff_ns'])
                            mount_clock.assert_called_once_with()
                            latch_clock.assert_not_called()
                            cleanup.insert(0,'secondary: procfs refusal timestamp unavailable: '+repr(clock_error))
                        elif view!='valid':
                            self.assertEqual(receipt['failure_ns'],47)
                        else:
                            self.assertEqual(receipt['failure_ns'],48 if again in failures else 49)
                        self.assertEqual(receipt['cleanup'],cleanup)
                self.assertEqual([call.args[0] for call in closed.call_args_list],
                                 [first] if view=='restricted' else [again,first])

    def test_pid_mounts_follow_visible_layer(self):
        def row(mid,parent,path):
            return f'{mid} {parent} 0:1 / {path} rw - proc proc rw\n'.encode()
        mounts = row(42,41,'/proc') + row(40,1,'/proc') + row(41,40,'/proc')
        hidden = row(51,50,'/proc/7/task') + row(50,40,'/proc/7') + row(52,41,'/proc/8')
        proc.select_mount(hidden + mounts,b'42')
        for extra in (row(53,42,'/proc/9'),row(53,999,'/proc/9'),
                      row(53,54,'/proc/9')+row(54,53,'/proc/9/task'),
                      row(53,55,'/proc/9/task')+row(55,42,'/proc/9')):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                proc.select_mount(hidden + mounts + extra,b'42')

    def test_group_cutoff_bounds_eligibility_poll_and_departure(self):
        leaf, pin, handle = 310, 11, 22
        info = (120, 900, True)
        inode = os.stat_result((0, 410, 3, 1, 0, 0, 0, 0, 0, 0))
        end = 135
        for crossing in ('already expired', 'first pin', 'register', 'absence inode', 'timely'):
            with self.subTest(crossing=crossing), supervisor.ExitStack() as stack:
                now = end if crossing == 'already expired' else 100
                probes = []
                def record(name):
                    nonlocal now
                    self.assertLess(now, end, name)
                    probes.append(name)
                    if name == crossing:
                        now = end
                def fstat(fd):
                    self.assertEqual(fd, pin)
                    record('absence inode' if 'numeric absence' in probes else 'identity inode' if probes else 'first pin')
                    return inode
                def stat(path, **kwargs):
                    if 'poll' in probes:
                        record('numeric absence')
                        raise FileNotFoundError()
                    record('numeric identity')
                    return inode
                def pinned(fd, pid, *, before=None):
                    record('pinned stat')
                    if 'poll' in probes:
                        raise FileNotFoundError()
                    return info, None
                def poll(timeout):
                    record('poll')
                    return [(handle, supervisor.select.POLLIN)]
                watcher = types.SimpleNamespace(register=lambda *_: record('register'), poll=poll)
                stack.enter_context(patch.object(supervisor, 'clock', lambda: now))
                stack.enter_context(patch.object(os, 'fstat', fstat))
                stack.enter_context(patch.object(os, 'stat', stat))
                acquire = stack.enter_context(patch.object(os, 'pidfd_open', return_value=handle))
                release = stack.enter_context(patch.object(os, 'close'))
                stack.enter_context(patch.object(supervisor, '_pidfd_name', side_effect=lambda *_: record('fdinfo')))
                stack.enter_context(patch.object(supervisor, '_stat', pinned))
                stack.enter_context(patch.object(supervisor.select, 'poll', return_value=watcher))
                account = types.SimpleNamespace(owner=100, previous={leaf:(pin, (120,900,False))},
                    cfg=dict(product_group_recheck=True, readonly_collector_group_recheck=False),
                    work_active=True, terminal_group_debit=False, receipt={'samples':[{'sequence':1}]})
                scan = supervisor.Measurement(account, 120, lambda:None, stack, scheduled_periodic=True)
                scan.obs = {}
                if crossing == 'timely':
                    with self.assertRaises(supervisor.LeafTransition):
                        scan.terminal_worker_recheck(leaf, pin, info, end)
                else:
                    scan.terminal_worker_recheck(leaf, pin, info, end)
                self.assertEqual(scan.departed, {leaf} if crossing == 'timely' else set())
                if crossing in ('already expired', 'first pin'):
                    self.assertEqual(probes, [] if crossing == 'already expired' else ['first pin'])
                    self.assertFalse(account.terminal_group_debit)
                    acquire.assert_not_called()
                    release.assert_not_called()
                else:
                    self.assertEqual(account.receipt['terminal_group_recheck_debits'], 1)
                    expected = 'original_pinned_absence' if crossing == 'timely' else 'unconfirmed'
                    self.assertEqual(scan.obs['terminal_group_recheck']['result'], expected)
                    acquire.assert_called_once_with(leaf, 0)
                    release.assert_called_once_with(handle)

    def test_publisher_and_worker_close_partial_reads_at_cutoff(self):
        for route in ('retiring publisher', 'terminal worker'):
            with self.subTest(route=route), supervisor.ExitStack() as stack:
                now, end = 100, 135
                opened, closed = [], []
                def open_file(path, flags, *, dir_fd=None):
                    self.assertLess(now, end, path)
                    opened.append(path)
                    return len(opened) + 20
                def read_file(fd, size):
                    nonlocal now
                    self.assertLess(now, end, 'late EOF read')
                    now = end
                    return b'partial'
                account = supervisor.Accounting(90, 1000, 8192, dict(interval_ns=20, lib=None))
                child = supervisor.Custody(account)
                child.pid = account.owner + 1
                stack.enter_context(patch.object(supervisor, 'clock', lambda: now))
                stack.enter_context(patch.object(os, 'open', open_file))
                stack.enter_context(patch.object(os, 'close', closed.append))
                stack.enter_context(patch.object(os, 'read', read_file))
                if route == 'retiring publisher':
                    stack.enter_context(patch.object(os, 'listdir', return_value=[str(account.owner)]))
                    stack.enter_context(patch.object(supervisor, '_wait_disposition'))
                    wait = stack.enter_context(patch.object(os, 'wait4'))
                    account.latch(OSError(5, 'prior refusal'))
                    with self.assertRaisesRegex(ValueError, 'original wait cutoff'):
                        child.reap(end)
                    wait.assert_not_called()
                    self.assertEqual(opened, [f'/proc/{account.owner}', 'status'])
                    self.assertEqual(account.receipt['failure_errno'], 5)
                else:
                    rows = supervisor._diagnose_terminal_workers(11, 300, 120, ['300','301','302'], end)
                    self.assertEqual([(row['tid'],row['result']) for row in rows], [(301,'unknown')])
                    self.assertEqual(opened, ['task/301', 'stat'])
                self.assertEqual(closed, [22, 21])

    def test_parent_handoff_closes_both_endpoints_before_retirement(self):
        open_fds = supervisor._open_fds
        inherited = open_fds() - {0,1,2}
        make_pipe, real_close = os.pipe2, os.close
        write_error = OSError(5,'write close')
        peer_error = OSError(5,'peer close')
        fork_error = OSError(11,'fork refused')
        for fork_failure, write_failure, peer_failure in (
            (None,write_error,None), (None,write_error,peer_error),
            (None,None,peer_error), (fork_error,write_error,peer_error),
        ):
            with self.subTest(fork=fork_failure,write=write_failure,peer=peer_failure):
                events, eof, writer = [], [], []
                parent, endpoint = socket.socketpair(socket.AF_UNIX,socket.SOCK_SEQPACKET)
                def pipe(flags):
                    wake, write = make_pipe(flags)
                    writer.append(write)
                    return wake, write
                def close_fd(fd):
                    nonlocal now
                    real_close(fd)
                    if fd in writer:
                        now = entry + 5_000_000
                        events.append('write')
                        if write_failure is not None: raise write_failure
                def close_peer():
                    nonlocal now
                    now = entry + 35_000_000
                    events.append('peer')
                    endpoint.close()
                    if peer_failure is not None: raise peer_failure
                def retire(custody,sock,wake):
                    events.append('retire')
                    try: eof.append(sock.recv(1) == b'')
                    except BlockingIOError: eof.append(False)
                def setup(a):
                    a.cfg['lib'] = None
                    a.receipt['entry_custody'] = {}
                peer = types.SimpleNamespace(setblocking=endpoint.setblocking,fileno=endpoint.fileno,close=close_peer)
                settings = dict(supervisor.TIMING,cancelled=lambda:None,parent_only_fds=())
                entry = 1_000_000_000
                now = entry
                with parent, endpoint, supervisor.ExitStack() as fixtures:
                    for name, value in (('_invoked_by', None), ('clock', lambda:now),
                            ('_open_fds', lambda:open_fds()-inherited), ('_visibility',lambda:None),
                            ('_setup',setup), ('_reserve',lambda *args:None), ('_prctl',lambda *args:None),
                            ('_root_view',lambda a:[]), ('_empty_wait',lambda:True)):
                        fixtures.enter_context(patch.object(supervisor,name,value))
                    fixtures.enter_context(patch.object(supervisor.Accounting,'sample',return_value={'end_ns':now}))
                    fixtures.enter_context(patch.object(supervisor.Custody,'retire',retire))
                    fixtures.enter_context(patch.object(socket,'socketpair',return_value=(parent,peer)))
                    fixtures.enter_context(patch.object(os,'pipe2',pipe))
                    fixtures.enter_context(patch.object(os,'close',close_fd))
                    fixtures.enter_context(patch.object(os,'fork',side_effect=fork_failure,return_value=42424))
                    with self.assertRaises(supervisor.SupervisionError) as caught:
                        supervisor.supervise(lambda _:None,entry_ns=now,deadline_ns=now+10**10,
                                             rss_limit=2**25,settings=settings)
                self.assertEqual(events,['write','peer','retire'])
                self.assertEqual(eof,[True])
                errors = [e for e in (fork_failure,write_failure,peer_failure) if e is not None]
                self.assertIs(caught.exception.__cause__,errors[0])
                failure_time = entry if fork_failure else entry + (5_000_000 if write_failure else 35_000_000)
                self.assertEqual(caught.exception.receipt['failure_ns'],failure_time)
                self.assertEqual(caught.exception.receipt['cleanup'],['secondary: '+repr(e) for e in errors[1:]])

    def test_failed_pin_replacement_closes_each_owned_descriptor_once(self):
        first = {1:'first',2:'second'}
        for duplicate_failure in (False,True):
            with self.subTest(duplicate_failure=duplicate_failure):
                previous = {1:(11,'first'),2:(12,'second')}
                account = supervisor.Accounting(10,500,8192,dict(interval_ns=100))
                account.previous = previous
                account.active_scan = {'attempts':[]}
                scan = types.SimpleNamespace(run=lambda *_:first,known={1:(21,),2:(22,)})
                primary = OSError('original failure')
                closed = []
                def duplicate(fd):
                    if duplicate_failure and fd == 22:
                        raise primary
                    return fd+100
                def close(fd):
                    closed.append(fd)
                    if fd == 11:
                        raise primary
                    if fd == 121:
                        raise OSError('replacement cleanup failure')
                with patch.object(supervisor,'Measurement',return_value=scan), \
                     patch.object(os,'dup',side_effect=duplicate), patch.object(os,'close',side_effect=close):
                    with self.assertRaises(OSError) as caught:
                        supervisor.Accounting.combined(account,2,lambda:None,False)
                self.assertIs(caught.exception,primary)
                self.assertIs(account.previous,previous)
                self.assertCountEqual(closed,[121] if duplicate_failure else [11,12,121,122])
                self.assertEqual(set(previous),{1,2} if duplicate_failure else set())

    def test_bootstrap_return_after_tick_uses_first_child_chunk(self):
        class CensusReached(Exception): pass
        send = supervisor._send
        for first_chunk,chunks in ((99,2),(100,3)):
            parent, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            with self.subTest(first_chunk=first_chunk), parent, peer:
                tick, now = 100, [80]
                memory = bytearray(16)
                cfg = dict(tick=tick, interval_ns=50, max_scan_ns=10, max_gap_ns=100,
                           reap_ns=10, memory=memory)
                child = types.SimpleNamespace(pid=2, handle=object(), launch_state='awaiting hello',
                                              launch_witness=lambda:{'ino':20})
                account = types.SimpleNamespace(cfg=cfg, receipt={}, deadline=1000, last_start=60,
                                                next_tick=tick, check=lambda:now[0])
                def sample(label, *args, **kwargs):
                    if label=='body-start':
                        return dict(sequence=2, end_ns=75)
                    self.assertEqual(label,'busy-admission')
                    return supervisor.Accounting.sample(account,label,*args,**kwargs)
                account.sample = sample
                def combined(*args, **kwargs):
                    raise CensusReached
                account.combined = combined
                def queue_bootstrap(sock, packet):
                    send(sock, packet)
                    self.assertEqual(supervisor._receive(peer), ['bootstrap',1,tick])
                    now[0] = first_chunk
                    for _ in range(chunks): supervisor._busy_chunk(memory)
                    now[0] = 110
                send(peer, ['hello',1,None])
                with patch.object(supervisor.select,'select',side_effect=[([parent],[],[]),([],[],[])]), \
                     patch.object(supervisor.signal,'pidfd_send_signal'), \
                     patch.object(supervisor,'_live_gate',side_effect=lambda *args:now[0]), \
                     patch.object(supervisor,'clock',side_effect=lambda:now[0]), \
                     patch.object(supervisor,'_send',side_effect=queue_bootstrap):
                    if first_chunk < tick:
                        with self.assertRaises(CensusReached):
                            supervisor._monitor(account,child,parent,object())
                    else:
                        with self.assertRaisesRegex(ValueError,'body not busy before scheduled tick'):
                            supervisor._monitor(account,child,parent,object())
                h = account.receipt['headroom_attempt']
                self.assertEqual(h['first_units'],chunks)
                self.assertEqual((h['bootstrap_begin_ns'],h['first_chunk_ns'],h['bootstrap_sent_ns']),
                                 (80,first_chunk,110))

    def test_monitor_polls_with_the_remaining_budget_after_preemption(self):
        ms=1_000_000
        due=90*ms
        wake,sock,pidfd=11,12,13
        class SampleDue(Exception): pass
        # The two half-millisecond waits differ only in the start of the cleanup reserve.
        cases=(('sample',due-ms//2,[ms//2]),('sample',due+ms,[0]),('sample',due-3*ms,[ms]*3),
               ('cancel',due-3*ms,[ms]),('cleanup cutoff',due-ms//2,[ms//2]))
        for outcome,resumed,expected in cases:
            with self.subTest(resumed=resumed,outcome=outcome):
                ready=outcome=='cancel'
                now=10*ms
                waits=[]
                class Child:
                    pid=10
                    launch_state='released'
                    @property
                    def handle(self):
                        nonlocal now
                        now=max(now,resumed)
                        return pidfd
                def poll(readers, _writers, _errors, timeout):
                    nonlocal now
                    self.assertEqual(readers,[wake,pidfd,sock])
                    delay=round(timeout*1e9)
                    waits.append(delay)
                    self.assertLessEqual(len(waits),len(expected))
                    now+=min(delay,ms//4) if ready else delay
                    return ([wake] if ready else [],[],[])
                cutoff=due if outcome=='cleanup cutoff' else due+2*ms
                cfg=dict(tick=0,interval_ns=ms,reap_ns=10*ms,max_gap_ns=120*ms,cancelled=lambda:None)
                account=supervisor.Accounting(0,cutoff+cfg['reap_ns'],8192,cfg)
                account.work_active=True
                account.next_tick=due
                with patch.object(account,'sample',side_effect=SampleDue) as sample, \
                     patch.object(supervisor,'clock',side_effect=lambda:now), \
                     patch.object(supervisor.select,'select',side_effect=poll), \
                     patch.object(supervisor.os,'read',return_value=b'x'):
                    if ready:
                        with self.assertRaisesRegex(ValueError,'body cancellation signal'):
                            supervisor._monitor(account,Child(),sock,wake)
                        sample.assert_not_called()
                    elif outcome=='cleanup cutoff':
                        with self.assertRaisesRegex(ValueError,'phase deadline cleanup reserve reached'):
                            supervisor._monitor(account,Child(),sock,wake)
                        self.assertEqual(now,cutoff)
                        sample.assert_not_called()
                        self.assertEqual(account.receipt['samples'],[])
                    else:
                        with self.assertRaises(SampleDue): supervisor._monitor(account,Child(),sock,wake)
                        self.assertEqual(now,max(due,resumed))
                        self.assertLess(now,cutoff)
                        sample.assert_called_once_with('periodic',Child.pid,
                            _periodic_capability=supervisor._PERIODIC_REMEASUREMENT_CAPABILITY)
                self.assertEqual(waits,expected)

    def test_busy_dispatch_uses_child_timestamp_across_late_send_return(self):
        # Scan ends at 120, grant begins at 122, and the parent resumes at 160.
        send = supervisor._send
        for admitted in (125, 150, 121, 151):
            parent, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            with self.subTest(admitted=admitted), parent, peer:
                now = [122]
                child = types.SimpleNamespace(launch_state='restricted', pid=2, handle=object())
                h = dict(scan_end_ns=120, first_units=0, last_units=2)
                cfg = dict(tick=100, interval_ns=50, max_scan_ns=10, max_gap_ns=100, reap_ns=10,
                           nice=0, memory=types.SimpleNamespace(close=lambda:None))
                sample = dict(sequence=2, start_ns=110, end_ns=120, scan_cpu_ns=9, member_count=2)
                account = types.SimpleNamespace(cfg=cfg, receipt={'headroom_attempt':h}, deadline=1000,
                    last_start=110, next_tick=150, check=lambda:now[0], sample=lambda *a, **kw:sample)
                def queue_grant(sock, packet):
                    send(sock, packet)
                    self.assertEqual(supervisor._receive(peer), ['grant',1,120])
                    send(peer, ['started',1,admitted])
                    now[0] = 160
                ready = [([],[],[]), ([parent],[],[]), StopIteration()]
                with patch.object(supervisor.select, 'select', side_effect=ready), \
                     patch.object(supervisor, '_live_gate', return_value=122), \
                     patch.object(supervisor, '_scheduler'), patch.object(supervisor, 'clock', side_effect=lambda:now[0]), \
                     patch.object(supervisor, '_send', side_effect=queue_grant):
                    if 122 <= admitted <= 150:
                        with self.assertRaises(StopIteration):
                            supervisor._monitor(account, child, parent, object())
                        self.assertEqual(child.launch_state, 'released')
                        self.assertEqual((h['sent_ns'],h['child_dispatch_ns'],h['send_return_ns']),
                                         (122,admitted,160))
                        self.assertNotIn('headroom_admission', account.receipt)
                    else:
                        with self.assertRaisesRegex(ValueError, 'invalid first real dispatch receipt'):
                            supervisor._monitor(account, child, parent, object())
                        self.assertNotIn('headroom_admission', account.receipt)

    @contextmanager
    def child_protocol(self):
        # Exercise the real child protocol in-process without changing caller state.
        with supervisor.ExitStack() as fixtures:
            child,parent=socket.socketpair(socket.AF_UNIX,socket.SOCK_SEQPACKET)
            fixtures.enter_context(child)
            fixtures.enter_context(parent)
            child.setblocking(False)
            parent.setblocking(False)
            root_handle,wake=os.pipe()
            fixtures.callback(os.close,root_handle)
            fixtures.callback(os.close,wake)
            for obj,name in ((supervisor,'_prctl'),(supervisor,'_scheduler'),(os,'dup2'),
                             (os,'register_at_fork'),(signal,'signal'),(signal,'set_wakeup_fd'),
                             (signal,'pthread_sigmask')):
                fixtures.enter_context(patch.object(obj,name))
            fixtures.enter_context(patch.object(supervisor,'_flag',return_value=0))
            fixtures.enter_context(patch.object(supervisor,'_open_fds',
                return_value={0,1,2,child.fileno(),root_handle,wake}))
            yield fixtures,child,parent,root_handle,wake

    def test_child_rechecks_cleanup_reserve_at_body_dispatch(self):
        send,receive=supervisor._send,supervisor._receive
        reserve_error='dispatch lacks next-scan and shared cleanup reserve'
        for admitted,dispatch,deadline,error in (
                (125,139,210,None), (125,140,210,reserve_error), (141,141,210,reserve_error),
                (150,150,300,None), (125,151,300,'body callable dispatch missed transfer tick')):
            with self.subTest(admitted=admitted,dispatch=dispatch,deadline=deadline), self.child_protocol() as protocol:
                fixtures,child,parent,root_handle,wake=protocol
                now=80
                packets,body_calls=[],[]
                def close_memory():
                    nonlocal now
                    now=admitted
                def child_receive(sock):
                    nonlocal now
                    packet=receive(sock)
                    if packet[:2]==['grant',1]:
                        now=110
                    return packet
                def child_send(sock,packet):
                    nonlocal now
                    send(sock,packet)
                    packets.append(receive(parent))
                    if packet[0]=='hello':
                        send(parent,['bootstrap',1,100])
                        send(parent,['grant',1,110])
                    elif packet[0]=='started':
                        now=dispatch
                    elif packet[0]=='done':
                        send(parent,['grant',2,now])
                def body(admit):
                    body_calls.append(now)
                    return 'result'
                cfg=dict(tick=100,interval_ns=50,max_scan_ns=10,reap_ns=10,max_gap_ns=100,
                         parent_only_fds=(),cancelled=lambda:None,split_write=None,
                         memory=types.SimpleNamespace(close=close_memory))
                fixtures.enter_context(patch.object(supervisor,'clock',side_effect=lambda:now))
                fixtures.enter_context(patch.object(supervisor,'_send',side_effect=child_send))
                fixtures.enter_context(patch.object(supervisor,'_receive',side_effect=child_receive))
                result=supervisor._child(body,child,os.getppid(),root_handle,wake,cfg,deadline,None,[None])
                self.assertEqual(packets[:2],[['hello',1,None],['started',1,admitted]])
                if error is None:
                    self.assertEqual((result,body_calls,packets[2:]),(0,[dispatch],[['done',2,'result']]))
                else:
                    self.assertEqual((result,body_calls,packets[2:]),(1,[],[['error',2,'ValueError: '+error]]))

    def test_split_acceptance_rechecks_reserve_before_returning_to_work(self):
        send,receive=supervisor._send,supervisor._receive
        for target,received,resumed,deadline,error in (
                ('capture',135,139,210,None), ('capture',135,140,210,'dispatch lacks next-scan and shared cleanup reserve'),
                ('install',135,170,400,None), ('install',135,171,400,'dispatch lacks next scan freshness reserve'),
                ('install',195,220,500,None)):
            with self.subTest(target=target,resumed=resumed), self.child_protocol() as protocol:
                fixtures,child,parent,root_handle,wake=protocol
                now=80
                packets,returned=[],[]
                target_sequence=2 if target=='capture' else 3
                def child_receive(sock):
                    nonlocal now
                    packet=receive(sock)
                    if packet[:2]==['grant',1]:
                        now=110
                    return packet
                def child_send(sock,packet):
                    nonlocal now
                    send(sock,packet)
                    kind,n,value=receive(parent)
                    packets.append([kind,n,value])
                    if kind=='hello':
                        send(parent,['bootstrap',1,100])
                        send(parent,['grant',1,110])
                    elif kind=='ask':
                        sample=[now,now]
                        if value==target:
                            sample=[received-5,received-1]
                            now=received
                        send(parent,['grant',n,sample])
                    elif kind=='split-accepted' and n==target_sequence:
                        now=resumed
                    elif kind=='done':
                        send(parent,['grant',n,now])
                def body(admit):
                    for label in ('capture','install'):
                        admit(label)
                        returned.append(label)
                    return 'result'
                cfg=dict(tick=100,interval_ns=50,max_scan_ns=10,reap_ns=10,max_gap_ns=100,
                         parent_only_fds=(),cancelled=lambda:None,memory=types.SimpleNamespace(close=lambda:None),
                         split_write={'cutoff_ns':received+2 if target=='install' else 200})
                fixtures.enter_context(patch.object(supervisor,'clock',side_effect=lambda:now))
                fixtures.enter_context(patch.object(supervisor,'_send',side_effect=child_send))
                fixtures.enter_context(patch.object(supervisor,'_receive',side_effect=child_receive))
                result=supervisor._child(body,child,os.getppid(),root_handle,wake,cfg,deadline,None,[None])
                self.assertEqual(packets.count(['split-accepted',target_sequence,received]),1)
                if error is None:
                    self.assertEqual((result,returned,packets[-1]),(0,['capture','install'],['done',4,'result']))
                else:
                    expected_labels=[] if target=='capture' else ['capture']
                    self.assertEqual((result,returned,packets[-1]),
                                     (1,expected_labels,['error',target_sequence+1,'ValueError: '+error]))

    def check_child_handoff_cancellation(self,target,mode):
        send,receive=supervisor._send,supervisor._receive
        kind,sequence={'started':('started',1),'capture':('split-accepted',2),'install':('split-accepted',3)}[target]
        with self.child_protocol() as protocol:
            fixtures,child,parent,root_handle,wake=protocol
            now=80
            delay_probe=False
            handlers,packets,work={},{},[]
            def cancellation_probe():
                nonlocal now,delay_probe
                if (kind,sequence) in packets:
                    if mode in ('cancel','cancel at reserve limit'):
                        self.fail('caller probe invoked after cancellation was latched')
                    if mode=='signal in probe':
                        handlers[signal.SIGTERM](signal.SIGTERM,None)
                if delay_probe:
                    delay_probe=False
                    now=140
                return None
            def child_receive(sock):
                nonlocal now
                packet=receive(sock)
                if packet[:2]==['grant',1]:
                    now=110
                return packet
            def child_send(sock,packet):
                nonlocal now,delay_probe
                send(sock,packet)
                op,n,value=receive(parent)
                packets.setdefault((op,n),[]).append(value)
                if op=='hello':
                    send(parent,['bootstrap',1,100])
                    send(parent,['grant',1,110])
                elif op=='ask':
                    send(parent,['grant',n,[now,now]])
                elif op=='done':
                    send(parent,['grant',n,now])
                if (op,n)==(kind,sequence):
                    now=140 if mode=='cancel at reserve limit' else 130
                    if mode in ('cancel','cancel at reserve limit'):
                        handlers[signal.SIGTERM](signal.SIGTERM,None)
                    elif mode=='slow probe':
                        delay_probe=True
            def body(admit):
                work.append('body')
                for label in ('capture','install'):
                    admit(label)
                    work.append(label)
                return 'result'
            cfg=dict(tick=100,interval_ns=50,max_scan_ns=10,reap_ns=10,max_gap_ns=100,
                     parent_only_fds=(),cancelled=cancellation_probe,memory=types.SimpleNamespace(close=lambda:None),
                     split_write={'cutoff_ns':150})
            fixtures.enter_context(patch.object(signal,'signal',side_effect=handlers.__setitem__))
            fixtures.enter_context(patch.object(supervisor,'clock',side_effect=lambda:now))
            fixtures.enter_context(patch.object(supervisor,'_send',side_effect=child_send))
            fixtures.enter_context(patch.object(supervisor,'_receive',side_effect=child_receive))
            if mode=='signal in poll':
                poller=supervisor.select.poll()
                def poll(timeout):
                    events=poller.poll(timeout)
                    if (kind,sequence) in packets:
                        handlers[signal.SIGTERM](signal.SIGTERM,None)
                    return events
                fixtures.enter_context(patch.object(supervisor.select,'poll',
                    return_value=types.SimpleNamespace(register=poller.register,poll=poll)))
            result=supervisor._child(body,child,os.getppid(),root_handle,wake,cfg,210,None,[None])
            self.assertEqual(packets[(kind,sequence)],[110])
            if mode=='healthy':
                self.assertEqual((result,work,packets[('done',4)]),(0,['body','capture','install'],['result']))
                return
            expected_work={'started':[],'capture':['body'],'install':['body','capture']}[target]
            self.assertEqual((result,work),(1,expected_work))
            reason=('dispatch lacks next-scan and shared cleanup reserve' if mode=='slow probe' else 'body cancellation')
            self.assertEqual(packets[('error',sequence+1)],['ValueError: '+reason])
            self.assertNotIn(('done',4),packets)

    def test_started_cancellation_precedes_body_dispatch(self):
        for mode in ('cancel','cancel at reserve limit','slow probe','healthy'):
            with self.subTest(mode=mode):
                self.check_child_handoff_cancellation('started',mode)

    def test_signal_during_child_probe_or_poll_precedes_dispatch(self):
        for mode in ('signal in probe','signal in poll'):
            with self.subTest(mode=mode):
                self.check_child_handoff_cancellation('started',mode)

    def test_split_ack_cancellation_precedes_writer_return(self):
        for label in ('capture','install'):
            for mode in ('cancel','cancel at reserve limit','slow probe','healthy'):
                with self.subTest(label=label,mode=mode):
                    self.check_child_handoff_cancellation(label,mode)

    def test_late_counter_not_read_twice(self):
        ticks=iter((0,8_000_000,9_000_000))
        counts=iter((0,2))
        data=busy.wait_for_overlap(lambda:next(counts),0,lambda:next(ticks),now=lambda:0,
                                   pause=lambda _:None,cutoff=8_000_000)
        self.assertEqual(data['observed_units'],0)
        self.assertEqual(next(counts),2)
    def test_refusal_peer_reset_requires_later_eof_within_drain_bound(self):
        reset=ConnectionResetError(supervisor.errno.ECONNRESET,'unread queued grant')
        for case in ('reset then EOF','empty packet without hangup','reset cap','normal handoff'):
            with self.subTest(case=case):
                account=types.SimpleNamespace(receipt={'failure_ns':0,'body_wait4':{'returned_ns':0}},
                    cfg={'grace_ns':1,'reap_ns':10,'lib':None},deadline=10,owner=1,check_previous=lambda _,before=None:None)
                child=supervisor.Custody(account)
                child.pid=2
                child.waited=child.set_here=child.wake_eof=True
                sock,peer_sock=socket.socketpair(socket.AF_UNIX,socket.SOCK_SEQPACKET)
                with sock,peer_sock, patch.object(supervisor,'clock',return_value=0), \
                     patch.object(supervisor,'_root_view',return_value=[]), patch.object(supervisor,'_empty_wait',return_value=True), \
                     patch.object(supervisor,'_prctl') as restore, patch.object(supervisor,'_flag',return_value=0):
                    if case!='empty packet without hangup':
                        peer_sock.close()
                    calls=[]
                    def receive(_):
                        calls.append(None)
                        if len(calls)==1 or case=='reset cap':
                            raise reset
                        return b''
                    peer=types.SimpleNamespace(recv=receive,fileno=sock.fileno)
                    if case=='normal handoff':
                        with self.assertRaises(ConnectionResetError):
                            child.streams(peer,None,10,refusal=False)
                        self.assertFalse(child.peer_eof)
                        continue
                    if case=='reset then EOF':
                        child.retire(peer,None)
                        self.assertEqual(account.receipt['retirement']['status'],'REFUSED_RETIRED')
                        self.assertTrue(child.peer_eof)
                        self.assertEqual(len(calls),2)
                        restore.assert_called_once()
                    else:
                        reason='producer drain evidence cap' if case=='reset cap' else 'empty packet without peer EOF'
                        with self.assertRaisesRegex(ValueError,reason):
                            child.retire(peer,None)
                        self.assertFalse(child.peer_eof)
                        self.assertTrue(account.receipt['retirement']['quarantine'])
                        restore.assert_not_called()
                    self.assertEqual(account.receipt['retirement']['peer_resets'],16 if case=='reset cap' else 1)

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
    @contextmanager
    def isolated_pair_observer(self):
        with tempfile.TemporaryDirectory() as d:
            out=Path(d)
            inventory=out/'inventory'
            inventory.mkdir()
            source=inventory/'path-scope.json'
            source.write_bytes(b'{}')
            manifest=inventory/'NS_PAIRED_READ_ONLY.sha256'
            manifest_bytes=f'{pair.sha(source.read_bytes())}  {source.name}\n'.encode()
            manifest.write_bytes(manifest_bytes)
            unit='omnigenis-ns-offline-1-2.service'
            def run(root,approved):
                pair.pair(unit,root,approved,'fixture-namespace','1','a'*64)
            with patch.object(pair,'HERE',inventory), patch.object(pair,'OUT',out), \
                 patch.object(pair.ns,'anchor',return_value=((1,2),'/'+unit)), \
                 patch.object(pair,'no_children',return_value=True), patch.object(pair.os,'listdir',return_value=['1']), \
                 patch.object(pair.signal,'getsignal',return_value=signal.SIG_DFL), \
                 patch.object(pair.ctypes,'CDLL') as libc, patch.object(pair,'source_identity',return_value={}):
                libc.return_value.prctl.return_value=0
                yield out,manifest,pair.sha(manifest_bytes),run

    def test_pair_checks_entries_from_the_approved_manifest_read(self):
        original_open=Path.open
        for tag in ('outer','entry'):
            with self.isolated_pair_observer() as (out,manifest,approved,run):
                (manifest.parent/'path-scope.json').write_bytes(b'changed')
                pin,expected=('0'*64,'manifest drift') if tag=='outer' else (approved,'pair source changed')
                opened=[]
                def count_open(path,*args,**kwargs):
                    if path==manifest:
                        opened.append(path)
                    return original_open(path,*args,**kwargs)
                with self.subTest(tag=tag), patch.object(Path,'open',count_open):
                    with self.assertRaisesRegex(RuntimeError,expected):
                        run(out/'pair-scratch-ns-1-2',pin)
                    self.assertEqual(opened,[manifest])

    def test_exit_71_retains_checkpoint_and_stops_without_exposing_unexpected_stderr(self):
        detail=dict(admission=False,refusal='reader could not retire',startup_timing={'refusal_ns':10},
                    overlap_wait=None,headroom=None,scan_label=None,scan_stage=None,relation=None,
                    body_exit=None,entered_callback=False,retirement={'status':'refused'})
        encoded=pair.jsonbytes(detail)
        samples=(('valid',encoded+b'\n',detail),('empty',b'',None),
                 ('warning',b'private diagnostic\n'+encoded,None),('encoding',b'\xffprivate',None),
                 ('unexpected',b'{"secret":"private diagnostic"}',None),
                 ('nonfinite',json.dumps(dict(detail,body_exit=float('nan'))).encode(),None),
                 ('oversized',encoded.ljust(65537,b' '),None))
        for tag,err,inner in samples:
            with self.isolated_pair_observer() as (out,_,approved,run):
                root=out/'pair-scratch-ns-1-2'
                publisher=types.SimpleNamespace(pid=123,returncode=71)
                with self.subTest(tag=tag), patch.object(pair.subprocess,'Popen',return_value=publisher) as start, \
                     patch.object(pair,'capture_publisher',return_value=(b'',err)):
                    with self.assertRaisesRegex(RuntimeError,'reader refused; no next phase'):
                        run(root,approved)
                    start.assert_called_once()
                    expected=dict(role='before',exit=71,observer_echild=True,admission=False)
                    if inner is None:
                        expected['inner_unparsed_sha256']=pair.sha(err)
                    else:
                        expected['inner']=inner
                    self.assertEqual(json.loads((root/'refusal-before.json').read_bytes()),expected)
                    self.assertFalse((root/'after-full.json').exists())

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
    def test_live_zero_rss_requires_terminal_proof_only_for_pinned_closing_body(self):
        nominal = (1,9,False)
        for closing, pid, observed, enabled, special in (
            (8,8,nominal,True,True), (None,8,nominal,True,False),
            (8,10,nominal,True,False), (8,8,(1,10,False),True,False),
            (8,8,(2,9,False),True,False), (8,8,nominal,False,False),
        ):
            with self.subTest(closing=closing,pid=pid,observed=observed,enabled=enabled):
                account = types.SimpleNamespace(owner=1,closing_body_pid=closing,previous={pid:(22,nominal)},
                                                cfg={'readonly_collector_group_recheck':enabled})
                scan = supervisor.Measurement(account,8,lambda:None,None)
                scan.obs = dict(members=[],partial_rss_bytes=0)
                with patch.object(supervisor,'_stat',return_value=(observed,0)):
                    with self.assertRaises(ValueError) as caught:
                        scan.read_rows({pid:nominal})
                self.assertEqual(isinstance(caught.exception,supervisor.ClosingBodyExit),special)
                self.assertEqual(scan.obs['members'],[])
                self.assertEqual(scan.obs['partial_rss_bytes'],0)

    def test_closing_body_requires_timely_successful_exit_on_its_original_pidfd(self):
        account=types.SimpleNamespace(active_scan={'start_ns':100},last_start=80,deadline=400,
                                      cfg={'max_scan_ns':35,'max_gap_ns':100,'reap_ns':50})
        def prove(account,before):
            before()
            return {'terminal':True}
        pin=types.SimpleNamespace(birth=9,proof=prove)
        child=types.SimpleNamespace(pid=8,handle=22,pin=pin)
        for ready, waited, final_time, success in ((True,(8,os.CLD_EXITED,0),134,True),
                (False,None,132,False),(True,None,132,False),(True,(9,os.CLD_EXITED,0),132,False),
                (True,(8,os.CLD_EXITED,1),132,False),(True,(8,os.CLD_KILLED,9),132,False),
                (True,(8,os.CLD_EXITED,0),136,False)):
            with self.subTest(ready=ready,waited=waited,final_time=final_time):
                now=120
                account.check=lambda:now
                terminal=types.SimpleNamespace(si_pid=waited[0],si_code=waited[1],si_status=waited[2]) if waited else None
                def observe_readiness(*args):
                    nonlocal now
                    now=130
                    return ([22] if ready else [],[],[])
                def observe_exit(*args):
                    nonlocal now
                    now=final_time
                    return terminal
                with patch.object(supervisor.select,'select',side_effect=observe_readiness) as poll, \
                     patch.object(supervisor.os,'waitid',side_effect=observe_exit) as witness:
                    if success:
                        self.assertEqual(supervisor._prove_closing_exit(account,child)['checked_ns'],134)
                    else:
                        with self.assertRaises(ValueError): supervisor._prove_closing_exit(account,child)
                    poll.assert_called_once_with([22],[],[],15/1e9)
                    if ready: witness.assert_called_once_with(os.P_PIDFD,22,supervisor.OBSERVE)

    def test_closing_wait_rechecks_budget_and_cancellation_after_preemption(self):
        millisecond=1_000_000
        child=types.SimpleNamespace(pid=8,handle=22,pin=types.SimpleNamespace(
            birth=9,proof=lambda *_:{'terminal':True}))
        terminal=types.SimpleNamespace(si_pid=8,si_code=os.CLD_EXITED,si_status=0)
        for outcome in ('timely','unreadable','cancelled'):
            with self.subTest(outcome=outcome):
                now=10*millisecond
                waits=[]
                cancelled=KeyboardInterrupt()
                def check():
                    if outcome=='cancelled' and waits: raise cancelled
                    return now
                account=types.SimpleNamespace(active_scan={'start_ns':0},last_start=0,
                    deadline=100*millisecond,cfg={'max_scan_ns':120*millisecond,
                    'max_gap_ns':120*millisecond,'reap_ns':10*millisecond},check=check)
                def poll(readers, _writers, _exceptions, timeout):
                    nonlocal now
                    self.assertEqual(readers,[22])
                    if not waits: now+=70*millisecond
                    duration=round(timeout*1e9)
                    waits.append(duration)
                    now+=duration
                    return ([22] if outcome=='timely' and now>=82*millisecond else [],[],[])
                with patch.object(supervisor.select,'select',side_effect=poll), \
                     patch.object(supervisor.os,'waitid',return_value=terminal) as witness:
                    if outcome=='timely':
                        proof=supervisor._prove_closing_exit(account,child)
                        self.assertEqual(proof['checked_ns'],82*millisecond)
                        witness.assert_called_once_with(os.P_PIDFD,22,supervisor.OBSERVE)
                    elif outcome=='unreadable':
                        with self.assertRaises(ValueError): supervisor._prove_closing_exit(account,child)
                        self.assertEqual(now,90*millisecond)
                        witness.assert_not_called()
                    else:
                        with self.assertRaises(KeyboardInterrupt) as caught:
                            supervisor._prove_closing_exit(account,child)
                        self.assertIs(caught.exception,cancelled)
                        self.assertEqual(len(waits),1)
                        witness.assert_not_called()
                self.assertTrue(all(0<delay<=millisecond for delay in waits))

    def test_group_pidfd_close_preserves_post_poll_cancellation_receipt(self):
        pin,pidfd=11,22
        inode=types.SimpleNamespace(st_dev=3,st_ino=410)
        for cancelled,close_fails in ((True,True),(True,False),(False,True),(False,False)):
            with self.subTest(cancelled=cancelled,close_fails=close_fails):
                now=100
                cancellation=None
                close_error=OSError(5,'group pidfd close failed')
                def poll(timeout):
                    nonlocal now,cancellation
                    self.assertEqual(timeout,0)
                    now=110
                    cancellation='during group poll' if cancelled else None
                    return [(pidfd,supervisor.select.POLLIN)]
                def close(fd):
                    nonlocal now
                    now=120
                    if close_fails:
                        raise close_error
                cfg=dict(interval_ns=10,max_gap_ns=1000,reap_ns=10,cancelled=lambda:cancellation,
                         product_group_recheck=False,readonly_collector_group_recheck=True)
                account=supervisor.Accounting(90,1000,8192,cfg)
                child,leaf=account.owner+1,account.owner+2
                info=(child,900,True)
                account.previous={leaf:(pin,(child,900,False))}
                account.receipt['samples'].append({'sequence':1})
                account.work_active=True
                observation={'stage':'member RSS','pid':leaf}
                account.active_scan={'attempts':[observation]}
                with supervisor.ExitStack() as fixtures:
                    measurement=supervisor.Measurement(account,child,account.check,fixtures,scheduled_periodic=True)
                    measurement.obs=observation
                    fixtures.enter_context(patch.object(supervisor,'clock',side_effect=lambda:now))
                    fixtures.enter_context(patch.object(os,'fstat',return_value=inode))
                    fixtures.enter_context(patch.object(os,'stat',return_value=inode))
                    fixtures.enter_context(patch.object(os,'pidfd_open',return_value=pidfd))
                    close_fd=fixtures.enter_context(patch.object(os,'close',side_effect=close))
                    fixtures.enter_context(patch.object(supervisor,'_pidfd_name'))
                    fixtures.enter_context(patch.object(supervisor,'_stat',return_value=(info,None)))
                    watcher=fixtures.enter_context(patch.object(supervisor.select,'poll')).return_value
                    watcher.poll.side_effect=poll
                    if cancelled or close_fails:
                        with self.assertRaises((OSError,ValueError)) as caught:
                            measurement.terminal_worker_recheck(leaf,pin,info,1000)
                        receipt=account.latch(caught.exception).receipt
                        if cancelled:
                            expected='ValueError: parent cancellation: during group poll'
                            self.assertEqual((receipt['failure'],receipt['failure_ns'],receipt['failure_errno']),
                                             (expected,110,None))
                        else:
                            self.assertIs(caught.exception,close_error)
                            self.assertEqual((receipt['failure_ns'],receipt['failure_errno']),(120,5))
                        secondary=[dict(pid=leaf,error='OSError',errno=5)] if cancelled and close_fails else []
                        self.assertEqual(receipt['incomplete_scan'].get('pin_cleanup_errors',[]),secondary)
                        self.assertFalse(receipt['automatic_retry'])
                    else:
                        self.assertIsNone(measurement.terminal_worker_recheck(leaf,pin,info,1000))
                        self.assertIsNone(account.receipt['failure'])
                    audit=observation['terminal_group_recheck']
                    self.assertEqual((audit.get('group_exit_observed',False),audit['result']),(not cancelled,'unconfirmed'))
                    watcher.poll.assert_called_once_with(0)
                    close_fd.assert_called_once_with(pidfd)

    def test_group_readiness_only_rebuilds_after_original_pin_is_proven_absent(self):
        leaf, pin, pidfd = 310, 11, 22
        info = (120,900,True)
        inode = types.SimpleNamespace(st_dev=3,st_ino=410)
        replacement = types.SimpleNamespace(st_dev=3,st_ino=411)
        gone = FileNotFoundError(2,'pinned stat gone')
        absent = FileNotFoundError(2,'numeric PID absent')
        for case in ('pin remains','pin readable at proof','numeric path absent','replacement PID'):
            with self.subTest(case=case):
                pin_reads = [(info,None), (info,None) if case=='pin remains' else gone]
                numeric_lookups = [inode]
                if case!='pin remains':
                    pin_reads.append((info,None) if case=='pin readable at proof' else gone)
                if case in ('numeric path absent','replacement PID'):
                    numeric_lookups.append(absent if case=='numeric path absent' else replacement)
                ledger = dict(samples=[{'sequence':1}])
                budget = types.SimpleNamespace(previous={leaf:(pin,(120,900,False))},
                    cfg=dict(product_group_recheck=False,readonly_collector_group_recheck=True),
                    terminal_group_debit=False,work_active=True,owner=100,receipt=ledger)
                watcher = types.SimpleNamespace(register=lambda *_:None,
                    poll=lambda _: [(pidfd,supervisor.select.POLLIN)])
                with supervisor.ExitStack() as stack:
                    measurement = supervisor.Measurement(budget,120,lambda:None,stack,scheduled_periodic=True)
                    measurement.obs = {}
                    stack.enter_context(patch.object(supervisor,'clock',return_value=100))
                    stack.enter_context(patch.object(os,'fstat',return_value=inode))
                    numeric_stat = stack.enter_context(patch.object(os,'stat',side_effect=numeric_lookups))
                    open_pidfd = stack.enter_context(patch.object(os,'pidfd_open',return_value=pidfd))
                    close = stack.enter_context(patch.object(os,'close'))
                    stack.enter_context(patch.object(supervisor,'_pidfd_name'))
                    pinned_stat = stack.enter_context(patch.object(supervisor,'_stat',side_effect=pin_reads))
                    stack.enter_context(patch.object(supervisor.select,'poll',return_value=watcher))
                    def recheck():
                        return measurement.terminal_worker_recheck(leaf,pin,info,1000)
                    if case=='numeric path absent':
                        with self.assertRaises(supervisor.LeafTransition):
                            recheck()
                        proof = dict(pid=leaf,ppid=120,start_ticks=900,proc_dev=3,proc_ino=410,
                                     pin_stat_error='FileNotFoundError',numeric_path_absent=True)
                        self.assertEqual(measurement.obs['transition'],proof)
                        self.assertEqual(measurement.obs['terminal_group_recheck']['proof'],proof)
                        self.assertEqual(measurement.departed,{leaf})
                    else:
                        if case=='pin remains':
                            self.assertIsNone(recheck())
                        else:
                            reason = 'detected numeric PID reuse' if case=='replacement PID' else 'pinned member still live or reparented'
                            with self.assertRaisesRegex(ValueError,reason+': '+str(leaf)):
                                recheck()
                        self.assertNotIn('transition',measurement.obs)
                        self.assertEqual(measurement.obs['terminal_group_recheck']['result'],'unconfirmed')
                        self.assertEqual(measurement.departed,set())
                    self.assertEqual([row.args for row in pinned_stat.call_args_list],[(pin,leaf)]*len(pin_reads))
                    self.assertEqual([(row.args,row.kwargs) for row in numeric_stat.call_args_list],
                                     [(('/proc/'+str(leaf),),{'follow_symlinks':False})]*len(numeric_lookups))
                    self.assertTrue(budget.terminal_group_debit)
                    self.assertEqual(ledger['terminal_group_recheck_debits'],1)
                    self.assertIsNone(recheck())
                    open_pidfd.assert_called_once_with(leaf,0)
                    close.assert_called_once_with(pidfd)

    def test_split_write_receipt_records_only_successfully_sent_packets(self):
        record = {'split_write_grants': []}
        policy = dict(lock_held=lambda: True, before_retired_ns=10, cutoff_ns=80,
                      before_sha256='a' * 64)
        account = types.SimpleNamespace(cfg={'split_write': policy}, receipt=record, check=lambda: None)
        def prepare(label, n, start):
            sample = dict(complete=True, sequence=n, start_ns=start, end_ns=start+2)
            return supervisor._split_capture_install_gate(account, label, n, sample, start+3)
        def send(grant, n, start):
            supervisor._acknowledge_grant(None, n, [start, start+2], done=False,
                                          policy=policy, record=record, split_grant=grant)

        capture = prepare('capture', 2, 20)
        self.assertEqual(record['split_write_grants'], [])
        with patch.object(supervisor, 'clock', return_value=24), \
             patch.object(supervisor, '_send', side_effect=BrokenPipeError):
            with self.assertRaises(BrokenPipeError):
                send(capture, 2, 20)
        self.assertEqual(record['split_write_grants'], [])
        with patch.object(supervisor, 'clock', side_effect=[24,25,44,45]), \
             patch.object(supervisor, '_send') as transmit:
            send(capture, 2, 20)
            install = prepare('install', 3, 40)
            send(install, 3, 40)
            self.assertEqual([c.args[1] for c in transmit.call_args_list],
                             [['grant', 2, [20,22]], ['grant', 3, [40,42]]])
        self.assertEqual([(g['label'], g['sent_ns'], g['send_return_ns']) for g in record['split_write_grants']],
                         [('capture',24,25), ('install',44,45)])

    def _monitor_body_packets(self, packets, receipt, sends, *, cancel_at_grant=False):
        child=types.SimpleNamespace(pid=12,handle=13,launch_state='awaiting hello',wake_eof=False,launch_witness=lambda:{'ino':22},
                                    reap=lambda _:True,streams=lambda *args,**kw:None)
        cfg=dict(tick=100,interval_ns=50,reap_ns=10,max_gap_ns=100,max_scan_ns=10,nice=0,
                 split_write=None,validate_helper_remeasurement=True,memory=types.SimpleNamespace(close=lambda:None))
        sock,wake=14,15
        now=80
        cancelled=False
        schedule=iter([(80,[sock]),(110,[]),(128,[sock])] + [(130,[sock])]*len(packets) + [(135,[child.handle])])
        def ready(*args):
            nonlocal now
            now,channels=next(schedule)
            return channels,[],[]
        def check():
            if cancelled:
                raise ValueError('parent cancellation')
            return now
        def sample(label,*args,**kw):
            nonlocal now
            if label=='busy-admission':
                receipt['headroom_attempt'].update(scan_end_ns=120,first_units=0,last_units=2)
                account.next_tick=150
                account.last_start=110
                now=122
                return dict(sequence=2,start_ns=110,end_ns=120,scan_cpu_ns=9,member_count=2)
            return dict(sequence=1,start_ns=now-1,end_ns=now,member_count=2,
                        members=[dict(pid=1,ppid=0,exited=False),dict(pid=12,ppid=1,exited=False)])
        reserve=supervisor._grant_reserve
        def grant_reserve(*args):
            nonlocal cancelled
            reserve(*args)
            cancelled=cancel_at_grant
        account=types.SimpleNamespace(cfg=cfg,check=check,owner=1,deadline=1000,last_start=80,next_tick=100,
                                      receipt=receipt,sample=sample,limit=2000)
        receipt['body_wait4']=dict(exitcode=0,ru_maxrss_bytes=100)
        with patch.object(supervisor.select,'select',side_effect=ready), \
             patch.object(supervisor,'clock',side_effect=lambda:now), patch.object(signal,'pidfd_send_signal'), \
             patch.object(supervisor,'_live_gate',side_effect=lambda *args:check()), patch.object(supervisor,'_scheduler'), \
             patch.object(supervisor,'_grant_reserve',side_effect=grant_reserve), \
             patch.object(supervisor,'_root_view',return_value=[]), patch.object(supervisor,'_empty_wait',return_value=True), \
             patch.object(supervisor,'_send',side_effect=lambda _,packet:sends.append(packet)), \
             patch.object(supervisor,'_receive',side_effect=[('hello',1,None),('started',1,125),*packets]):
            return supervisor._monitor(account,child,sock,wake)

    def test_started_receipt_requires_body_evidence_for_admission(self):
        for packet in (('error',2,'body callable dispatch missed transfer tick'),('ask',2,'checkpoint'),
                       ('validate-helper',2,None),('done',2,'result')):
            with self.subTest(first_packet=packet[0]):
                receipt,sends={},[]
                if packet[0]=='error':
                    with self.assertRaisesRegex(ValueError,'body callable dispatch missed transfer tick'):
                        self._monitor_body_packets([packet],receipt,sends)
                    self.assertNotIn('headroom_admission',receipt)
                    attempt=receipt['headroom_attempt']
                    self.assertEqual(attempt['child_dispatch_ns'],125)
                    self.assertNotIn('child_admitted_ns',attempt)
                else:
                    packets=[packet] if packet[0]=='done' else [packet,('done',3,'result')]
                    self.assertEqual(self._monitor_body_packets(packets,receipt,sends),'result')
                    admission=receipt['headroom_admission']
                    self.assertEqual(admission['child_admitted_ns'],125)
                    self.assertEqual(admission['body_evidence'],dict(kind=packet[0],sequence=2))

    def test_parent_cancellation_at_ordinary_ask_withholds_grant(self):
        sends=[]
        with self.assertRaisesRegex(ValueError,'parent cancellation'):
            self._monitor_body_packets([('ask',2,'checkpoint')],{},sends,cancel_at_grant=True)
        self.assertEqual(sends,[['bootstrap',1,100],['grant',1,120]])

    def test_parent_cancellation_before_validate_helper_grant(self):
        for cancel in (True,False):
            with self.subTest(cancel=cancel):
                sends=[]
                packets=[('validate-helper',2,None),('done',3,'result')]
                if cancel:
                    with self.assertRaisesRegex(ValueError,'parent cancellation'):
                        self._monitor_body_packets(packets,{},sends,cancel_at_grant=True)
                    self.assertEqual(sends,[['bootstrap',1,100],['grant',1,120]])
                else:
                    self.assertEqual(self._monitor_body_packets(packets,{},sends),'result')
                    self.assertEqual(sends,[['bootstrap',1,100],['grant',1,120],
                                            ['grant',2,[129,130]],['grant',3,130]])

    def test_child_acceptance_is_the_split_grant_cutoff(self):
        policy = {'cutoff_ns':80}
        record = {'split_write_grants':[]}
        grant = {'sequence':2,'label':'capture'}
        def dispatch():
            supervisor._acknowledge_grant(None,2,[20,22],done=False,policy=policy,record=record,split_grant=grant)
        with patch.object(supervisor,'clock',return_value=80), patch.object(supervisor,'_send') as transmit:
            with self.assertRaisesRegex(ValueError,'expired before send'): dispatch()
            transmit.assert_not_called()
            self.assertEqual(record['split_write_grants'],[])
        with patch.object(supervisor,'clock',side_effect=[75,82,82]), patch.object(supervisor,'_send'):
            dispatch()
        self.assertEqual(grant['send_return_ns'],82)
        self.assertIsNone(grant['accepted_ns'])
        with patch.object(supervisor,'_send') as transmit:
            with self.assertRaisesRegex(ValueError,'expired'):
                supervisor._accept_split_grant(None,2,80,policy)
            transmit.assert_not_called()
            supervisor._accept_split_grant(None,2,79,policy)
            transmit.assert_called_once_with(None,['split-accepted',2,79])
        for seq, stamp in ((1,79),(True,79),(2,74),(2,80),(2,True)):
            with self.subTest(seq=seq,stamp=stamp), self.assertRaises(ValueError):
                supervisor._confirm_split_grant(record,seq,stamp,policy,85)
        supervisor._confirm_split_grant(record,2,79,policy,85)
        self.assertEqual(grant['accepted_ns'],79)
        with self.assertRaises(ValueError):
            supervisor._confirm_split_grant(record,2,79,policy,86)

    def test_split_acceptance_binds_the_received_socket_packet(self):
        policy={'cutoff_ns':200}
        record={'split_write_grants':[]}
        cfg=dict(interval_ns=10,max_scan_ns=15,max_gap_ns=100,reap_ns=5)
        parent,child=socket.socketpair(socket.AF_UNIX,socket.SOCK_SEQPACKET)
        with parent,child:
            parent.setblocking(False)
            child.setblocking(False)
            for seq,label in ((2,'capture'),(3,'install')):
                grant={'sequence':seq,'label':label}
                sending=100+seq*10
                with patch.object(supervisor,'clock',side_effect=[sending,sending+3]):
                    supervisor._acknowledge_grant(parent,seq,[sending-5,sending-2],done=False,
                                                  policy=policy,record=record,split_grant=grant)
                packet=supervisor._receive(child)
                received=sending+1
                supervisor._accept_exchange_grant('ask',packet,seq,cfg,sending-8,received,sending+92,400)
                supervisor._accept_split_grant(child,seq,received,policy)
                op,n,stamp=supervisor._receive(parent)
                self.assertEqual(op,'split-accepted')
                supervisor._confirm_split_grant(record,n,stamp,policy,sending+4)
            supervisor._acknowledge_grant(parent,4,160,done=True,policy=policy,record=record)
            self.assertEqual(supervisor._receive(child),['grant',4,160])
            self.assertEqual([g['accepted_ns'] for g in record['split_write_grants']],[121,131])

    def check_work_grant_return(self,kind):
        send,receive=supervisor._send,supervisor._receive
        validate=supervisor._accept_exchange_grant
        # Requests start at 110. Receipt must precede 210; dispatch has its own reserve.
        # Each row records the grant sample, receipt time and later dispatch time.
        cases=(
            (130,139,139,210,False,None),
            (130,140,140,210,False,'dispatch lacks next-scan and shared cleanup reserve'),
            (130,139,140,210,False,'dispatch lacks next-scan and shared cleanup reserve'),
            (130,170,170,400,False,None),
            (130,171,171,400,False,'dispatch lacks next scan freshness reserve'),
            (190,209,209,500,False,None),
            (190,192,220,500,False,None),
            (208,210,210,500,False,'stale or invalid admission'),
            (190,192,231,500,True,'body cancellation'),
        )
        for sample,received,dispatch,deadline,cancel,error in cases:
            with self.subTest(sample=sample,received=received,dispatch=dispatch,deadline=deadline,cancel=cancel), \
                 self.child_protocol() as protocol:
                fixtures,child,parent,root_handle,wake=protocol
                now=80
                probe_due=False
                packets,work=[],[]
                def child_receive(sock):
                    nonlocal now
                    packet=receive(sock)
                    if packet[:2]==['grant',1]:
                        now=110
                    elif packet[:2]==['grant',2]:
                        now=received
                    return packet
                def child_send(sock,packet):
                    send(sock,packet)
                    op,n,value=receive(parent)
                    packets.append([op,n,value])
                    if op=='hello':
                        send(parent,['bootstrap',1,100])
                        send(parent,['grant',1,110])
                    elif op==kind:
                        send(parent,['grant',n,[sample,sample+1]])
                    elif op=='done':
                        send(parent,['grant',n,now])
                def validate_grant(op,*args):
                    nonlocal probe_due
                    validate(op,*args)
                    if op==kind:
                        probe_due=True
                def cancelled():
                    nonlocal now,probe_due
                    if probe_due:
                        now=dispatch
                        probe_due=False
                        if cancel: return 'cancelled after receipt'
                    return None
                def body(admit):
                    if kind=='ask': admit('checkpoint')
                    else: admit.before_validate_helper()
                    work.append(now)
                    return 'result'
                cfg=dict(tick=100,interval_ns=50,max_scan_ns=10,reap_ns=10,max_gap_ns=100,
                         parent_only_fds=(),cancelled=cancelled,memory=types.SimpleNamespace(close=lambda:None),
                         split_write=None,validate_helper_remeasurement=kind=='validate-helper')
                fixtures.enter_context(patch.object(supervisor,'clock',side_effect=lambda:now))
                fixtures.enter_context(patch.object(supervisor,'_send',side_effect=child_send))
                fixtures.enter_context(patch.object(supervisor,'_receive',side_effect=child_receive))
                fixtures.enter_context(patch.object(supervisor,'_accept_exchange_grant',side_effect=validate_grant))
                result=supervisor._child(body,child,os.getppid(),root_handle,wake,cfg,deadline,None,[None])
                expected_request=[kind,2,'checkpoint' if kind=='ask' else None]
                self.assertEqual(packets[:3],[['hello',1,None],['started',1,110],expected_request])
                if error is None:
                    self.assertEqual((result,work,packets[3:]),(0,[dispatch],[['done',3,'result']]))
                else:
                    self.assertEqual((result,work,packets[3:]),(1,[],[['error',3,'ValueError: '+error]]))

    def test_ordinary_grant_rechecks_cancellation_and_reserve_before_return(self):
        self.check_work_grant_return('ask')

    def test_validate_helper_rechecks_cancellation_and_reserve_before_return(self):
        self.check_work_grant_return('validate-helper')

    def test_work_grant_fixture_distinguishes_receipt_from_dispatch(self):
        reserve=supervisor._grant_reserve
        for kind in ('ask','validate-helper'):
            with self.subTest(kind=kind):
                stamps=[]
                def record(cfg,now,sample,deadline):
                    if sample==130 and deadline==210:
                        stamps.append(now)
                    return reserve(cfg,now,sample,deadline)
                with patch.object(supervisor,'_grant_reserve',side_effect=record):
                    self.check_work_grant_return(kind)
                # Timely twice, refused at receipt, then timely receipt and refused dispatch.
                self.assertEqual(stamps,[139,139,140,139,140])

    def test_receiver_rechecks_sample_freshness_at_delivery(self):
        cfg = dict(interval_ns=10, max_scan_ns=15, max_gap_ns=50, reap_ns=5)
        for kind in ('ask', 'validate-helper'):
            def accept(stamp, now, deadline=1000):
                supervisor._accept_exchange_grant(kind, ['grant',2,stamp], 2, cfg, 99, now, 149, deadline)
            with self.subTest(kind=kind):
                accept([100,111], 125)
                with self.assertRaisesRegex(ValueError, 'freshness reserve'):
                    accept([100,111], 126)
                with self.assertRaisesRegex(ValueError, 'cleanup reserve'):
                    accept([100,111], 125, deadline=155)
                for invalid in (111, [98,111], [111,100], [100,126], [True,111], [100,111,112]):
                    with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                        accept(invalid, 125)
        supervisor._accept_exchange_grant('done', ['grant',3,111], 3, cfg, 99, 148, 149, 1000)

    def test_incomplete_split_write_has_no_done_acknowledgement(self):
        with patch.object(supervisor,'_send') as send:
            for grants in ([],[{}],[{'accepted_ns':10},{'accepted_ns':None}]):
                with self.assertRaisesRegex(ValueError,'missing split write grant'):
                    supervisor._acknowledge_grant(None,3,100,done=True,policy={},record={'split_write_grants':grants})
            send.assert_not_called()
            supervisor._acknowledge_grant(None,3,100,done=True,policy={},
                                          record={'split_write_grants':[{'accepted_ns':10},{'accepted_ns':20}]})
            send.assert_called_once_with(None,['grant',3,100])

    def test_rejects_other_run_even_before_reading_any_snapshot(self):
        unit = 'omnigenis-ns-offline-1-2.service'
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(ValueError,'run identity'):
                verifier.verify(Path(d), {'run_id':'b'*64, 'worker_unit':unit}, run_id='a'*64, worker_unit=unit)

    def test_replacement_pin_cutoff_keeps_previous_identity_evidence(self):
        identities={1:(0,1,False),2:(1,2,False),3:(1,3,False)}
        for crossing in ('measurement','first dup','last dup','at limit'):
            with self.subTest(crossing=crossing), supervisor.ExitStack() as stack:
                now=10
                account=supervisor.Accounting(10,1000,1<<20,dict(interval_ns=100,max_scan_ns=20,
                    max_gap_ns=300,cancelled=lambda:None))
                previous={pid:(10+pid,info) for pid,info in identities.items()}
                account.previous=previous.copy()
                account.receipt['fork_begin_ns']=5
                acquired,closed=[],[]
                def measurement(scan,obs,closing):
                    nonlocal now
                    obs['members']=[supervisor._record(pid,info,1) for pid,info in identities.items()]
                    if crossing=='measurement': now=31
                    return identities
                def duplicate(fd):
                    nonlocal now
                    acquired.append(fd)
                    if (fd==11 and crossing=='first dup') or (fd==13 and crossing=='last dup'):
                        now=31
                    elif fd==13 and crossing=='at limit':
                        now=30
                    return fd+100
                def close(fd):
                    closed.append(fd)
                    if fd==111 and crossing=='last dup':
                        raise OSError(5,'replacement close')
                stack.enter_context(patch.object(supervisor,'clock',side_effect=lambda:now))
                stack.enter_context(patch.object(supervisor.Measurement,'run',measurement))
                stack.enter_context(patch.object(os,'dup',side_effect=duplicate))
                stack.enter_context(patch.object(os,'close',side_effect=close))
                if crossing=='at limit':
                    sample=account.sample('periodic',2)
                    self.assertEqual((sample['complete'],sample['end_ns']),(True,30))
                    self.assertEqual((acquired,closed),([11,12,13],[11,12,13]))
                    self.assertEqual(account.previous,{pid:(110+pid,info) for pid,info in identities.items()})
                    continue
                with self.assertRaisesRegex(ValueError,'scan duration exceeded') as caught:
                    account.sample('periodic',2)
                receipt=account.latch(caught.exception).receipt
                expected={'measurement':[],'first dup':[11],'last dup':[11,12,13]}[crossing]
                self.assertEqual(acquired,expected)
                self.assertEqual(closed,[fd+100 for fd in expected])
                self.assertEqual(account.previous,previous)
                self.assertEqual((receipt['failure_ns'],receipt['samples']),(31,[]))
                self.assertEqual(receipt['incomplete_scan'].get('pin_cleanup_errors',[]),
                                 [dict(pid=1,error='OSError',errno=5)] if crossing=='last dup' else [])

    def test_replacement_pin_rollback_records_secondary_close_errors(self):
        for fail_close in (False,True):
            with self.subTest(fail_close=fail_close):
                account=supervisor.Accounting(10,1000,8192,dict(interval_ns=100))
                account.previous={1:(11,(0,1,False)),2:(12,(1,2,False)),3:(13,(1,3,False))}
                account.active_scan={'attempts':[]}
                first={pid:info for pid,(_,info) in account.previous.items()}
                scan=types.SimpleNamespace(run=lambda *_:first,known=account.previous)
                primary=OSError(24,'duplicate refused')
                def close(fd):
                    if fail_close: raise OSError(5,'close refused')
                with patch.object(supervisor,'Measurement',return_value=scan), \
                     patch.object(os,'dup',side_effect=[101,102,primary]), patch.object(os,'close',side_effect=close) as closed:
                    with self.assertRaises(OSError) as caught:
                        account.combined(2,lambda:None,False)
                    receipt=account.latch(caught.exception).receipt
                self.assertIs(caught.exception,primary)
                self.assertEqual(receipt['failure_errno'],24)
                self.assertIn('duplicate refused',receipt['failure'])
                self.assertEqual([call.args for call in closed.call_args_list],[(101,),(102,)])
                self.assertEqual(set(account.previous),{1,2,3})
                self.assertEqual(receipt['incomplete_scan'].get('pin_cleanup_errors',[]),
                    [dict(pid=pid,error='OSError',errno=5) for pid in (1,2)] if fail_close else [])

    def test_final_empty_closing_poll_checks_latched_cancellation(self):
        for signal_during_poll in (True,False):
            with self.subTest(cancelled=signal_during_poll):
                now=100
                cancelled=None
                account=supervisor.Accounting(90,400,8192,dict(interval_ns=50,max_scan_ns=15,
                    max_gap_ns=100,reap_ns=50,cancelled=lambda:cancelled))
                account.active_scan={'start_ns':90}
                account.work_active=True
                def empty(readers,writers,errors,timeout):
                    nonlocal now,cancelled
                    self.assertEqual((readers,timeout),([22],5/1e9))
                    now=105
                    if signal_during_poll: cancelled=signal.SIGTERM
                    return [],[],[]
                with patch.object(supervisor,'clock',side_effect=lambda:now), \
                     patch.object(supervisor.select,'select',side_effect=empty) as poll, patch.object(os,'waitid') as wait:
                    reason='parent cancellation' if signal_during_poll else 'closing body not terminal within scan budget'
                    with self.assertRaisesRegex(ValueError,reason) as caught:
                        supervisor._prove_closing_exit(account,types.SimpleNamespace(handle=22))
                    self.assertIn(reason,account.latch(caught.exception).receipt['failure'])
                self.assertEqual(poll.call_count,1)
                wait.assert_not_called()

    def test_closing_monitor_retires_wake_eof_but_waits_for_original_pidfd(self):
        sock,wake,pidfd=14,15,13
        now=80
        samples=[]
        cfg=dict(tick=100,interval_ns=50,max_scan_ns=10,max_gap_ns=100,reap_ns=10,nice=0,
                 split_write=None,memory=types.SimpleNamespace(close=lambda:None))
        receipt={'body_wait4':dict(exitcode=0,ru_maxrss_bytes=100)}
        child=types.SimpleNamespace(pid=12,handle=pidfd,launch_state='awaiting hello',wake_eof=False,
              launch_witness=lambda:{'ino':22},reap=unittest.mock.Mock(return_value=True),streams=unittest.mock.Mock())
        account=types.SimpleNamespace(cfg=cfg,owner=1,check=lambda:now,last_start=80,deadline=1000,
                                      receipt=receipt,limit=2000,next_tick=100)
        def sample(label,*args,**kwargs):
            nonlocal now
            samples.append(label)
            if label=='busy-admission':
                receipt['headroom_attempt'].update(scan_end_ns=120,first_units=0,last_units=2)
                account.next_tick=150
                account.last_start=110
                now=122
                return dict(sequence=2,start_ns=110,end_ns=120,scan_cpu_ns=9,member_count=2)
            if label=='periodic': account.next_tick=200
            return dict(sequence=len(samples),start_ns=now-1,end_ns=now)
        account.sample=sample
        schedule=iter(((80,[sock]),(110,[]),(128,[sock]),(130,[sock]),(133,[wake]),
                       (150,[]),(150,[]),(155,[pidfd])))
        def poll(channels,*unused):
            nonlocal now
            now,ready=next(schedule)
            if child.wake_eof:
                self.assertEqual(channels,[pidfd])
                child.reap.assert_not_called()
            return ready,[],[]
        with patch.object(supervisor.select,'select',side_effect=poll), patch.object(os,'read',return_value=b'') as read, \
             patch.object(supervisor,'clock',side_effect=lambda:now), patch.object(signal,'pidfd_send_signal'), \
             patch.object(supervisor,'_scheduler'), patch.object(supervisor,'_live_gate',side_effect=lambda *args:now), \
             patch.object(supervisor,'_root_view',return_value=[]), patch.object(supervisor,'_empty_wait',return_value=True), \
             patch.object(supervisor,'_send'), patch.object(supervisor,'_receive',
                 side_effect=[('hello',1,None),('started',1,125),('done',2,'result')]):
            self.assertEqual(supervisor._monitor(account,child,sock,wake),'result')
        self.assertEqual(samples,['body-start','busy-admission','body-handoff','periodic'])
        read.assert_called_once_with(wake,4096)
        child.reap.assert_called_once_with(account.deadline)
        child.streams.assert_called_once_with(sock,wake,account.deadline,refusal=False)

    def test_queued_started_authenticates_before_due_periodic_census(self):
        class CensusObserved(Exception): pass
        for poll_ready,value,valid in (('first',122,True),('first',150,True),('first',121,False),('first',151,False),
                                       ('first',True,False),('refresh',125,True),('refresh',151,False),
                                       ('absent',None,False),('cancel',125,False)):
            with self.subTest(poll_ready=poll_ready,value=value):
                sock,wake,pidfd=14,15,13
                headroom=dict(scan_end_ns=120,sent_ns=122,send_return_ns=160)
                child=types.SimpleNamespace(pid=12,handle=pidfd,launch_state='awaiting start receipt')
                cfg=dict(tick=100,interval_ns=50,max_gap_ns=100,reap_ns=10)
                account=types.SimpleNamespace(cfg=cfg,receipt={'headroom_attempt':headroom},last_start=110,
                    deadline=1000,next_tick=150,check=lambda:160,sample=unittest.mock.Mock(side_effect=CensusObserved))
                polls=[[sock]] if poll_ready=='first' else [[],{'refresh':[sock],'absent':[],'cancel':[wake,sock]}[poll_ready]]
                with patch.object(supervisor,'clock',return_value=160), \
                     patch.object(supervisor.select,'select',side_effect=[(fds,[],[]) for fds in polls]) as poll, \
                     patch.object(os,'read',return_value=b'x') as wake_read, patch.object(supervisor,'_send') as grant, \
                     patch.object(supervisor,'_receive',return_value=('started',1,value)) as read:
                    if valid:
                        with self.assertRaises(CensusObserved):
                            supervisor._monitor(account,child,sock,wake)
                        self.assertEqual(child.launch_state,'released')
                        self.assertEqual(headroom['child_dispatch_ns'],value)
                        account.sample.assert_called_once_with('periodic',child.pid,
                            _periodic_capability=supervisor._PERIODIC_REMEASUREMENT_CAPABILITY)
                    elif poll_ready=='absent':
                        with self.assertRaises(CensusObserved):
                            supervisor._monitor(account,child,sock,wake)
                        account.sample.assert_called_once_with('periodic',child.pid,_periodic_capability=None)
                    elif poll_ready=='cancel':
                        with self.assertRaisesRegex(ValueError,'body cancellation signal'):
                            supervisor._monitor(account,child,sock,wake)
                        wake_read.assert_called_once_with(wake,4096)
                        account.sample.assert_not_called()
                    else:
                        with self.assertRaisesRegex(ValueError,'invalid first real dispatch receipt'):
                            supervisor._monitor(account,child,sock,wake)
                        self.assertNotIn('child_dispatch_ns',headroom)
                        account.sample.assert_not_called()
                    if not valid:
                        self.assertEqual(child.launch_state,'awaiting start receipt')
                        self.assertNotIn('child_dispatch_ns',headroom)
                    self.assertEqual(poll.call_args_list,[unittest.mock.call([wake,pidfd,sock],[],[],0)]*len(polls))
                    if poll_ready in ('absent','cancel'): read.assert_not_called()
                    else: read.assert_called_once_with(sock)
                    grant.assert_not_called()
                self.assertNotIn('headroom_admission',account.receipt)


    def test_periodic_census_rebuilds_only_for_an_unprotected_initial_open_with_confirmed_absence(self):
        import itertools
        for case in ('absent','protected','stat missing','reappeared'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                account=supervisor.Accounting(10,50000,8*supervisor.PAGESIZE,dict(
                    interval_ns=10000,max_scan_ns=10000,max_gap_ns=10000,cancelled=lambda:None))
                account.receipt['fork_begin_ns']=10
                root=Path(directory)
                owner=account.owner
                child,transient=owner+1,owner+2
                for pid,parent in ((owner,0),(child,owner)):
                    task=root/str(pid)/'task'/str(pid)
                    task.mkdir(parents=True)
                    (task/'children').write_text(str(child) if pid==owner else '')
                    fields=['S']+['0']*21
                    fields[1],fields[19],fields[21]=str(parent),'20','1'
                    (root/str(pid)/'stat').write_text(f'{pid} (member) '+' '.join(fields))
                subject=child if case=='protected' else transient
                visiting=root/str(subject)
                if subject==transient: visiting.mkdir()
                scans=[]
                probes=[]
                real_open,real_scandir=os.open,os.scandir
                def scandir(path):
                    if path=='/proc':
                        scans.append(len(account.receipt['samples']))
                        return real_scandir(root)
                    return real_scandir(path)
                def open_proc(path,flags,*,dir_fd=None):
                    if path==f'/proc/{subject}' and scans:
                        probes.append(len(scans))
                        if len(probes)==1:
                            if case=='protected': raise FileNotFoundError(2,'protected directory disappeared')
                            if case!='stat missing': visiting.rmdir()
                        elif case=='reappeared':
                            # Return the name only at the closing absence check.
                            visiting.mkdir()
                    target=root/path[6:] if path.startswith('/proc/') else path
                    return real_open(target,flags,dir_fd=dir_fd)
                with patch.object(os,'scandir',side_effect=scandir), patch.object(os,'open',side_effect=open_proc), \
                     patch.object(supervisor,'clock',side_effect=itertools.count(20).__next__):
                    try:
                        def sample():
                            return account.sample('periodic',child,
                                _periodic_capability=supervisor._PERIODIC_REMEASUREMENT_CAPABILITY)
                        if case=='absent':
                            completed=sample()
                            self.assertEqual(account.receipt['samples'],[completed])
                            first,=completed['incomplete_measurements']
                            proof=completed['periodic_remeasurement']
                            self.assertEqual(proof['eligibility'],'supervisor_scheduled_periodic')
                            absence=proof['numeric_name_absence']
                            self.assertEqual((proof['unknown_pid'],absence['pid'],absence['identity']),
                                             (subject,subject,'UNKNOWN'))
                            self.assertIs(absence['numeric_name_absent'],True)
                            self.assertLess(first['end_ns'],proof['replacement_start_ns'])
                            self.assertLess(proof['replacement_start_ns'],absence['observed_ns'])
                            self.assertEqual({row['pid'] for row in completed['members']},{owner,child})
                        else:
                            reason=('numeric name present at replacement endpoint' if case=='reappeared'
                                    else 'unknown or non-leaf process departure')
                            with self.assertRaisesRegex(ValueError,reason): sample()
                            self.assertEqual(account.receipt['samples'],[])
                            first=account.active_scan['attempts'][0]
                        self.assertEqual(first['first_read_failure']['errno'],2)
                        self.assertEqual(first['first_read_failure']['pid'],subject)
                        retries=int(case in ('absent','reappeared'))
                        self.assertEqual(account.receipt['periodic_remeasurements'],retries)
                        self.assertEqual(scans,[0]*(1+retries))
                        self.assertEqual(probes,[1,2] if retries else [1])
                        if retries:
                            unknown=first['unknown_census']
                            self.assertEqual((unknown['pid'],unknown['identity'],unknown['stage']),
                                             (subject,'UNKNOWN','initial_proc_directory_open'))
                            self.assertIs(unknown['identity_observed'],False)
                        else:
                            self.assertNotIn('unknown_census',first)
                    finally:
                        supervisor._close_tree(account.previous)

    def check_cli_refusal(self,origin,storage):
        import io, pathlib, runpy
        from contextlib import redirect_stderr
        import reader_evidence_binding
        unit='omnigenis-ns-offline-1-2.service'
        with self.isolated_pair_observer() as (out,manifest,approved,_):
            inventory=manifest.parent
            # Execute the public script in this disposable qualification bundle.
            program=inventory/'pair_namespace_relay_read.py'
            program.write_bytes(Path(pair.__file__).read_bytes())
            (inventory/'supervisor_namespace_overlap_v2.py').touch()
            source=out/'source'; source.mkdir()
            for name in ('reader_base_replay.py','verify_reader_recheck_candidate.py'):
                (source/name).touch()
            redirected=types.ModuleType('pathlib')
            redirected.__dict__.update(vars(pathlib))
            def cli_path(*parts):
                return out if parts==('/run/ogn-stage2-output',) else Path(*parts)
            redirected.Path=cli_path
            root=out/'pair-scratch-ns-1-2'
            refusal=root/'refusal-before.json'
            original_open=Path.open
            pending=refusal.with_suffix('.pending')

            @contextmanager
            def failing_writer(stream):
                with stream:
                    def write(raw):
                        stream.write(raw[:1])
                        raise OSError('private storage detail')
                    yield types.SimpleNamespace(write=write)

            def open_file(path,*args,**kwargs):
                if path==pending and storage=='denied':
                    raise PermissionError('private storage detail')
                stream=original_open(path,*args,**kwargs)
                return failing_writer(stream) if path==pending and storage=='partial' else stream
            proc=unittest.mock.Mock(pid=123,returncode=0)
            proc.communicate.return_value=(b'{}',b'')
            io_error=OSError(5,'private phase I/O detail')
            if origin=='timeout':
                proc.communicate.side_effect=subprocess.TimeoutExpired(['fixture publisher'],122)
                proc.wait.side_effect=subprocess.TimeoutExpired(['fixture publisher'],1)
                lines=['publisher timed out; no next phase','publisher reap failed: TimeoutExpired']
                expected=dict(refusal='publisher did not retire within bounded cleanup',
                              cleanup=lines[1:],admission=False)
            elif origin=='reader':
                proc.returncode=70
                lines=['reader refused; no next phase']
                expected=dict(role='before',exit=70,observer_echild=True,admission=False)
            elif origin in ('launch','capture'):
                lines=['phase I/O failed (OSError, errno 5); no next phase']
                expected=dict(role='before',refusal='phase I/O failed',exception_type='OSError',errno=5,admission=False)
                if origin=='capture':
                    proc.communicate.side_effect=io_error
                    proc.stdout.close.side_effect=PermissionError(13,'private cleanup detail')
                    lines.append('publisher stdout close failed: PermissionError')
                    expected['cleanup']=lines[1:]
            else:
                lines=['verification refused; no next phase']
                expected=dict(refusal='fixture verification',admission=False)
            stderr=io.StringIO()
            argv=[str(program),'pair',unit,str(root),approved,'fixture-namespace','1','a'*64]
            with patch.dict(sys.modules,{'pathlib':redirected}), patch.object(sys,'path',sys.path.copy()), \
                 patch.object(sys,'argv',argv), patch.object(Path,'open',open_file), \
                 patch.object(os,'waitid',side_effect=ChildProcessError), \
                 patch.object(subprocess,'Popen',return_value=proc,side_effect=io_error if origin=='launch' else None) as launch, \
                 patch.object(reader_evidence_binding,'verify',side_effect=ValueError('fixture verification')), \
                 redirect_stderr(stderr), self.assertRaises(SystemExit) as stopped:
                runpy.run_path(str(program),run_name='__main__')
            self.assertEqual(stopped.exception.code,72)
            if origin in ('launch','capture'):
                self.assertIs(stopped.exception.__context__.__cause__,io_error)
            launch.assert_called_once()
            self.assertEqual(launch.call_args.args[0][7],'before')
            self.assertFalse(any(root.glob('*-full.json')))
            self.assertFalse(any(root.glob('*-observation.json')))
            if origin in ('timeout','capture'):
                proc.kill.assert_called_once_with()
                proc.wait.assert_called_once_with(timeout=1)
                proc.stdout.close.assert_called_once_with()
                proc.stderr.close.assert_called_once_with()
            if storage=='ok':
                self.assertEqual(json.loads(refusal.read_bytes()),expected)
            else:
                error='PermissionError' if storage=='denied' else 'OSError'
                lines.append('refusal checkpoint failed: '+error)
                self.assertFalse(refusal.exists())
            if storage=='partial':
                self.assertEqual(pending.read_bytes(),b'{')
            else:
                self.assertFalse(pending.exists())
            self.assertEqual(stderr.getvalue().splitlines(),lines)

    def test_pair_cli_reports_failed_refusal_checkpoint(self):
        for storage in ('ok','denied'):
            with self.subTest(storage=storage):
                self.check_cli_refusal('verification',storage)

    def test_pair_cli_retains_timeout_reap_and_checkpoint_diagnostics(self):
        for storage in ('ok','denied','partial'):
            with self.subTest(storage=storage):
                self.check_cli_refusal('timeout',storage)

    def test_pair_cli_retains_reader_refusal_on_storage_failure(self):
        for storage in ('ok','denied','partial'):
            with self.subTest(storage=storage):
                self.check_cli_refusal('reader',storage)

    def test_pair_cli_preserves_launch_and_capture_io_refusals(self):
        for origin in ('launch','capture'):
            for storage in ('ok','denied','partial'):
                with self.subTest(origin=origin,storage=storage):
                    self.check_cli_refusal(origin,storage)

    def test_final_phase_refusals_checkpoint_before_success_files(self):
        self.check_phase_publication(('missing','hash','namespace','native','between phases','success'))

    def test_after_preflight_records_source_or_custody_refusal_before_launch(self):
        self.check_phase_publication(('source drift','custody drift'))

    def test_phase_success_waits_for_both_synced_files(self):
        self.check_phase_publication(('sync before-full','sync before-observation',
                                      'sync after-full','sync after-observation','success'))

    def test_phase_publication_io_refusal_respects_observation_commit(self):
        self.check_phase_publication(('link after-observation','link after-observation and refusal',
                                      'cleanup after-observation','success'))

    def check_phase_publication(self,faults):
        import io
        from contextlib import redirect_stdout,redirect_stderr
        for fault in faults:
            with self.isolated_pair_observer() as (out,_,approved,run):
                with self.subTest(fault=fault):
                    root=out/'pair-scratch-ns-1-2'
                    started=[]
                    def start(cmd,**kwargs):
                        started.append(cmd[7])
                        return types.SimpleNamespace(pid=123,returncode=0)
                    def verify(raw,obs,exp,**kwargs):
                        role=obs['role']
                        path=root/('capture-'+role)/'QUALIFIED_SNAPSHOT.json'
                        state='new' if fault=='between phases' and role=='after' else 'fixed'
                        snap=pair.jsonbytes(dict(pagination_complete=True,native_transports=[1,2],
                            fixture_state=state,evidence_sha256='invalid' if fault=='native' else pair.inv.digest(state)))
                        path.parent.mkdir()
                        if fault!='missing': path.write_bytes(snap)
                        return {'snapshot':dict(path=str(path),bytes=len(snap),sha256='0'*64 if fault=='hash' else pair.sha(snap))}
                    fsync=os.fsync
                    storage=OSError(5,'phase storage unavailable')
                    def sync(fd):
                        path=Path(os.readlink(f'/proc/self/fd/{fd}'))
                        if path.parent==root and fault=='sync '+path.stem:
                            raise storage
                        fsync(fd)
                    real_link,real_unlink=os.link,Path.unlink
                    def link(src,dst):
                        if fault.startswith('link after-observation') and dst==root/'after-observation.json':
                            raise storage
                        if fault=='link after-observation and refusal' and dst==root/'refusal-after.json':
                            raise PermissionError(13,'private refusal checkpoint detail')
                        real_link(src,dst)
                    def unlink(path,*args,**kwargs):
                        if fault=='cleanup after-observation' and path==root/'after-observation.pending':
                            raise storage
                        return real_unlink(path,*args,**kwargs)
                    report=pair.jsonbytes({'record':{'entry_custody':{'pid_ns':[1,2]}}})
                    def before_committed():
                        return (root/'before-observation.json').is_file()
                    with patch.object(os,'fsync',side_effect=sync), patch.object(pair.subprocess,'Popen',side_effect=start), \
                         patch.object(os,'link',side_effect=link), patch.object(Path,'unlink',unlink), \
                         patch.object(pair,'source_identity',side_effect=lambda:{'changed':True} if fault=='source drift' and before_committed() else {}), \
                         patch.object(pair,'no_children',side_effect=lambda:not (fault=='custody drift' and before_committed())), \
                         patch.object(pair,'capture_publisher',return_value=(report,b'')), \
                         patch.object(pair,'verify',side_effect=verify), \
                         patch.object(pair.inv,'native_identity',side_effect=lambda snap:snap['fixture_state']), \
                         patch.object(pair.ns,'boundary',return_value=(1,3) if fault=='namespace' else (1,2)):
                        if fault in ('success','cleanup after-observation'):
                            stdout,stderr=io.StringIO(),io.StringIO()
                            with redirect_stdout(stdout),redirect_stderr(stderr):
                                run(root,approved)
                            summary=json.loads(stdout.getvalue())
                            self.assertIs(summary['admission'],False)
                            self.assertEqual([phase['role'] for phase in summary['phases']],['before','after'])
                            self.assertEqual(stderr.getvalue().splitlines(),
                                ['committed observation staging cleanup failed: OSError'] if fault=='cleanup after-observation' else [])
                            self.assertEqual(started,['before','after'])
                            self.assertFalse(list(root.glob('refusal-*.json')))
                            self.assertTrue((root/'after-observation.json').is_file())
                            self.assertEqual([p.name for p in root.glob('*.pending')],
                                             ['after-observation.pending'] if fault=='cleanup after-observation' else [])
                        elif fault in ('source drift','custody drift'):
                            with self.assertRaisesRegex(RuntimeError,'phase preflight refused') as stopped:
                                run(root,approved)
                            reason='observer source drift' if fault=='source drift' else 'observer has unreconciled children'
                            self.assertEqual(str(stopped.exception.__cause__),reason)
                            self.assertEqual(json.loads((root/'refusal-after.json').read_bytes()),
                                             dict(role='after',refusal=reason,admission=False))
                            self.assertEqual(started,['before'])
                            self.assertTrue(before_committed())
                            self.assertFalse((root/'after-full.json').exists())
                            self.assertFalse((root/'after-observation.json').exists())
                        elif fault.startswith(('sync ','link ')):
                            refused=fault.split()[1].split('-')[0]
                            with self.assertRaisesRegex(RuntimeError,'phase I/O failed') as stopped:
                                run(root,approved)
                            self.assertIs(stopped.exception.__cause__,storage)
                            self.assertEqual(started,['before','after'] if refused=='after' else ['before'])
                            refusal=root/('refusal-'+refused+'.json')
                            if fault=='link after-observation and refusal':
                                self.assertFalse(refusal.exists())
                                self.assertEqual(stopped.exception.__notes__,['refusal checkpoint failed: PermissionError'])
                            else:
                                self.assertEqual(json.loads(refusal.read_bytes()),dict(role=refused,refusal='phase I/O failed',
                                                 exception_type='OSError',errno=5,admission=False))
                            for suffix in ('-full.json','-observation.json'):
                                self.assertEqual((root/(refused+suffix)).exists(),fault.startswith('link ') and suffix=='-full.json')
                                if refused=='after':
                                    self.assertTrue((root/('before'+suffix)).is_file())
                        else:
                            with self.assertRaises((OSError,ValueError,RuntimeError)):
                                run(root,approved)
                            refused='after' if fault=='between phases' else 'before'
                            self.assertEqual(started,['before','after'] if refused=='after' else ['before'])
                            evidence=json.loads((root/('refusal-'+refused+'.json')).read_bytes())
                            self.assertIs(evidence['admission'],False)
                            self.assertTrue(evidence['refusal'])
                            self.assertFalse((root/(refused+'-full.json')).exists())
                            self.assertFalse((root/(refused+'-observation.json')).exists())
                            if refused=='after': self.assertTrue((root/'before-full.json').is_file())

    def test_accept_refreshes_timeout_after_worker_liveness_probe(self):
        for probe_end,expected in ((.991,.009),(1.0,None),(1.01,None)):
            with self.subTest(probe_end=probe_end):
                now=.95
                delays=[]
                def alive():
                    nonlocal now
                    now=probe_end
                stream=unittest.mock.Mock()
                listener=unittest.mock.Mock()
                listener.settimeout.side_effect=delays.append
                listener.accept.return_value=(stream,None)
                with patch.object(peer.time,'monotonic',side_effect=lambda:now), \
                     patch.object(peer,'check_peer',return_value=21):
                    if expected is None:
                        with self.assertRaisesRegex(ValueError,'relay accept deadline'):
                            peer.accept_one(listener,'omnigenis-ns-offline-1-2.service',1.0,alive=alive)
                        listener.accept.assert_not_called()
                        self.assertEqual(delays,[])
                    else:
                        self.assertEqual(peer.accept_one(listener,'omnigenis-ns-offline-1-2.service',1.0,
                                                         alive=alive),(stream,21))
                        self.assertEqual(len(delays),1)
                        self.assertAlmostEqual(delays[0],expected)

    def test_broker_command_preserves_refusal_and_releases_all_owners(self):
        for primary,fail in ((KeyboardInterrupt(),{'kill','reap','stdout','stderr','pin'}),
                             (ValueError('bounded read refused'),{'reap'}),
                             (None,{'stdout','stderr'}),(None,set())):
            with self.subTest(primary=type(primary).__name__,fail=sorted(fail)):
                events=[]
                errors={name:OSError(5,name) for name in fail}
                if 'reap' in fail: errors['reap']=subprocess.TimeoutExpired(['gh'],.5)
                def action(name):
                    events.append(name)
                    if name in errors: raise errors[name]
                def wait(*,timeout):
                    self.assertEqual(timeout,.5)
                    action('reap')
                def bounded(*args):
                    if primary is not None: raise primary
                    return '{}'
                proc=types.SimpleNamespace(poll=lambda:None if primary is not None else 0,
                    kill=lambda:action('kill'),wait=wait,stdout=types.SimpleNamespace(close=lambda:action('stdout')),
                    stderr=types.SimpleNamespace(close=lambda:action('stderr')))
                with patch.object(read_broker.tr,'get_pin',return_value=29), \
                     patch.object(read_broker.subprocess,'Popen',return_value=proc), \
                     patch.object(read_broker.tr,'bounded',side_effect=bounded), \
                     patch.object(read_broker.os,'close',side_effect=lambda fd:action('pin')):
                    def invoke():
                        return read_broker.invoke_gh([str(read_broker.tr.GH),'api'],cwd=None,env=None,
                                                     timeout=4,check=lambda:None)
                    if primary is not None or fail:
                        with self.assertRaises(BaseException) as stopped: invoke()
                        self.assertIs(stopped.exception,primary if primary is not None else errors['stdout'])
                        self.assertEqual(len(getattr(stopped.exception,'__notes__',[])),
                                         len(fail) if primary is not None else len(fail)-1)
                    else:
                        self.assertEqual(invoke(),'{}')
                self.assertEqual(events,(['kill'] if primary is not None else [])+['reap','stdout','stderr','pin'])

    def test_checkpoint_close_keeps_the_first_storage_error(self):
        real_open, real_sync = Path.open, os.fsync
        for case in ('success', 'sync only', 'close only', 'sync and close'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                pending = root/'before-observation.pending'
                sync_error = OSError(5, 'sync failed')
                close_error = PermissionError(13, 'close failed')
                closed, active = [], []

                def opened(path, *args, **kwargs):
                    raw = real_open(path, *args, **kwargs)
                    if path != pending: return raw
                    active.append(raw.fileno())
                    stream = unittest.mock.MagicMock(wraps=raw)
                    stream.__enter__.return_value = stream
                    def close():
                        closed.append(path)
                        raw.close()
                        if 'close' in case: raise close_error
                    stream.close.side_effect = close
                    stream.__exit__.side_effect = lambda *_: stream.close()
                    return stream

                def sync(fd):
                    if active and fd == active[0] and 'sync' in case: raise sync_error
                    real_sync(fd)

                with patch.object(Path, 'open', opened), patch.object(os, 'fsync', side_effect=sync):
                    if case == 'success':
                        pair.publish_phase(root, 'before', b'report', {'bound': True})
                    else:
                        with self.assertRaises(OSError) as failed:
                            pair.publish_phase(root, 'before', b'report', {'bound': True})
                self.assertEqual(closed, [pending])
                self.assertEqual((root/'before-observation.json').exists(), case == 'success')
                self.assertEqual((root/'before-full.json').exists(), case == 'success')
                if case == 'success':
                    self.assertEqual((root/'before-full.json').read_bytes(), b'report')
                    continue
                primary = failed.exception
                self.assertIs(primary, sync_error if 'sync' in case else close_error)
                refusal = root/'refusal-before.json'
                with self.assertRaises(RuntimeError):
                    pair.refuse_caused(refusal, 'phase I/O failed', dict(errno=primary.errno), primary)
                detail = json.loads(refusal.read_bytes())
                self.assertEqual(detail['errno'], primary.errno)
                self.assertEqual(detail.get('cleanup', []),
                                 ['checkpoint stream close failed: PermissionError'] if case == 'sync and close' else [])

    def test_ledger_stream_close_preserves_prelink_failure(self):
        real_fdopen = os.fdopen
        for case in ('success', 'sync only', 'close only', 'sync and close'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as name:
                ledger = Path(name)/'ledger.json'
                sync_error = OSError(5, 'ledger sync failed')
                close_error = PermissionError(13, 'ledger close failed')
                closed = []
                def fdopen(fd, mode):
                    raw = real_fdopen(fd, mode)
                    stream = unittest.mock.MagicMock(wraps=raw)
                    stream.__enter__.return_value = stream
                    def close():
                        closed.append(fd)
                        raw.close()
                        if 'close' in case: raise close_error
                    stream.close.side_effect = close
                    stream.__exit__.side_effect = lambda *_: stream.close()
                    return stream
                with patch.object(os, 'fdopen', side_effect=fdopen), \
                     patch.object(os, 'fsync', side_effect=sync_error if 'sync' in case else None):
                    if case == 'success':
                        read_broker.publish_ledger(ledger, b'ledger')
                        self.assertEqual(ledger.read_bytes(), b'ledger')
                    else:
                        with self.assertRaises(OSError) as failed:
                            read_broker.publish_ledger(ledger, b'ledger')
                        self.assertIs(failed.exception, sync_error if 'sync' in case else close_error)
                        self.assertEqual(getattr(failed.exception, '__notes__', []),
                                         ['ledger stream close failed: PermissionError'] if case == 'sync and close' else [])
                        self.assertFalse(ledger.exists())
                    self.assertEqual(len(closed), 1)
                    self.assertFalse(ledger.with_suffix('.tmp').exists())

    def test_ledger_sync_failure_survives_temporary_file_cleanup(self):
        import io
        from contextlib import redirect_stderr
        for sync_fails,unlink_fails in ((True,True),(True,False),(False,True),(False,False)):
            with self.subTest(sync=sync_fails,unlink=unlink_fails), tempfile.TemporaryDirectory() as directory:
                root=Path(directory)
                unit='omnigenis-ns-offline-1-2.service'
                ledger=root/('broker-'+unit+'.json')
                pending=ledger.with_suffix('.tmp')
                original_unlink,original_stat,fsync=Path.unlink,Path.stat,os.fsync
                sync_error=OSError('fixture ledger sync')
                cleanup_error=PermissionError('fixture temporary file')
                def sync(fd):
                    if sync_fails: raise sync_error
                    fsync(fd)
                def unlink(path,*args,**kwargs):
                    if path==pending and unlink_fails: raise cleanup_error
                    original_unlink(path,*args,**kwargs)
                def stat(path,*args,**kwargs):
                    if path==root: return types.SimpleNamespace(st_uid=1000,st_mode=0o700)
                    return original_stat(path,*args,**kwargs)
                def accept(*args,**kwargs):
                    return io.BytesIO(),os.open(os.devnull,os.O_RDONLY)
                listener=unittest.mock.Mock(family=socket.AF_UNIX)
                listener.getsockopt.return_value=1
                with patch.object(read_broker,'Path',return_value=root), patch.object(Path,'stat',stat), \
                     patch.object(read_broker,'scoped'), patch.object(read_broker,'accept_one',side_effect=accept), \
                     patch.object(read_broker,'phase',return_value=[]), patch.object(os,'fsync',sync), \
                     patch.object(Path,'unlink',unlink), redirect_stderr(io.StringIO()):
                    if sync_fails or unlink_fails:
                        with self.assertRaises(OSError) as stopped:
                            read_broker.serve(listener,unit,'fixture','a'*64)
                        self.assertIs(stopped.exception,sync_error if sync_fails else cleanup_error)
                        notes=['ledger temporary file cleanup failed: PermissionError'] if sync_fails and unlink_fails else []
                        self.assertEqual(getattr(stopped.exception,'__notes__',[]),notes)
                    else:
                        read_broker.serve(listener,unit,'fixture','a'*64)
                self.assertEqual(ledger.exists(),not sync_fails)
                self.assertEqual(pending.exists(),unlink_fails)

    def test_broker_closes_the_executable_pin_when_acquisition_reaches_the_deadline(self):
        from stage2_relay_contract import dispatch
        args=['/repos/drhudsonandrade/OmniGenis/pulls/208','--method','GET']
        request=json.dumps(dict(api_args=args,timeout_s=4,deadline_monotonic_s=104.0)).encode()
        now=101.25
        def acquire():
            nonlocal now
            self.assertLess(now,104.0)
            now=104.0
            return 29
        check=unittest.mock.Mock()
        def invoke(argv,*,cwd,timeout,env,deadline):
            self.assertEqual((timeout,deadline),(2.75,104.0))
            return read_broker.invoke_gh(argv,cwd=cwd,timeout=timeout,env=env,deadline=deadline,check=check)
        with patch.object(read_broker.time,'monotonic',side_effect=lambda:now), \
             patch.object(read_broker.tr,'get_pin',side_effect=acquire) as pin, \
             patch.object(read_broker.os,'close') as close, \
             patch.object(read_broker.subprocess,'Popen',side_effect=AssertionError('expired broker launch')) as start:
            with self.assertRaisesRegex(ValueError,'broker command deadline'):
                dispatch(request,projection=read_broker.m,restrict=read_broker.restricted_gh,
                         invoke=invoke,remaining=lambda:20,shared_deadline=True)
            pin.assert_called_once_with()
            check.assert_called_once_with()
            close.assert_called_once_with(29)
            start.assert_not_called()

    def test_postgrant_relay_preserves_original_deadline_at_broker_command(self):
        import stage2_postgrant_relay_v2 as relay_module
        args=['/repos/drhudsonandrade/OmniGenis/pulls/208','--method','GET']
        reply='{"id":208}'
        for arrival in (101.25,104.0):
            with self.subTest(arrival=arrival), supervisor.ExitStack() as stack:
                client,server=socket.socketpair()
                pin,peer_pin=socket.socketpair()
                for sock in (client,server,pin,peer_pin): stack.enter_context(sock)
                now=100.0
                commands=[]
                def grant(label):
                    nonlocal now
                    self.assertEqual(label,'helper')
                    now=100.75
                def connect(*,cutoff,check):
                    nonlocal now
                    self.assertEqual(cutoff,104.0)
                    now=101.0
                    return client
                relay=relay_module.PostGrantRelay(connect,gh=read_broker.tr.GH,admit=grant,
                                                  check=lambda:None,deadline=120)
                relay.shared_deadline=True
                stack.callback(relay.close)
                original_recv=channel._recv
                def receive(sock,seq,bound,deadline,check):
                    nonlocal now
                    if sock is client:
                        now=arrival
                        # The complete request is already on the local stream.
                        wire=server.recv(4096,socket.MSG_PEEK)
                        frame_seq,size=channel.HEADER.unpack(wire[:channel.HEADER.size])
                        self.assertEqual((frame_seq,size),(1,len(wire)-channel.HEADER.size))
                        self.assertEqual(json.loads(wire[channel.HEADER.size:]).get('deadline_monotonic_s'),104.0)
                        client.shutdown(socket.SHUT_WR)
                        def invoke(argv,*,cwd,timeout,env,check,deadline):
                            nonlocal now
                            self.assertEqual(argv,[str(read_broker.tr.GH),'api',*args])
                            self.assertAlmostEqual(timeout,104-arrival)
                            now+=.25  # Preemption after parsing and before command entry.
                            return read_broker.invoke_gh(argv,cwd=cwd,timeout=timeout,env=env,
                                                         check=check,deadline=deadline)
                        rows=read_broker.phase(server,pin,end=120,invoke=invoke,shared_deadline=True)
                        self.assertEqual(len(rows),1)
                    return original_recv(sock,seq,bound,deadline,check)
                def bounded(proc,cutoff,limit,check):
                    commands.append(cutoff)
                    check()
                    return reply
                proc=unittest.mock.Mock()
                proc.poll.return_value=0
                stack.enter_context(patch.object(channel.time,'monotonic',side_effect=lambda:now))
                stack.enter_context(patch.object(channel,'_recv',side_effect=receive))
                stack.enter_context(patch.object(read_broker.tr,'get_pin',side_effect=lambda:os.dup(pin.fileno())))
                stack.enter_context(patch.object(read_broker.tr,'bounded',side_effect=bounded))
                start=stack.enter_context(patch.object(read_broker.subprocess,'Popen',return_value=proc))
                if arrival==104:
                    with self.assertRaisesRegex(ValueError,'client deadline'):
                        relay([str(read_broker.tr.GH),'api',*args],cwd=None,timeout=4,env={})
                    start.assert_not_called()
                    self.assertEqual(commands,[])
                else:
                    self.assertEqual(relay([str(read_broker.tr.GH),'api',*args],cwd=None,timeout=4,env={}),reply)
                    start.assert_called_once()
                    self.assertEqual(commands,[104.0])
        from stage2_relay_contract import dispatch
        base=dict(api_args=args,timeout_s=4)
        for extra in ({},{'deadline_monotonic_s':True},{'deadline_monotonic_s':100.0},
                      {'deadline_monotonic_s':105.0},{'deadline_monotonic_s':float('nan')}):
            with self.subTest(invalid_cutoff=extra), patch.object(channel.time,'monotonic',return_value=100.0):
                invoke=unittest.mock.Mock()
                with self.assertRaises(ValueError):
                    dispatch(json.dumps(dict(base,**extra)).encode(),projection=read_broker.m,
                             restrict=read_broker.restricted_gh,invoke=invoke,remaining=lambda:10,shared_deadline=True)
                invoke.assert_not_called()


    def test_peer_pin_is_obtained_from_the_connected_socket(self):
        import errno
        option = getattr(socket, 'SO_PEERPIDFD', 77)
        actual_group = Path('/proc/self/cgroup').read_text()
        stream, other = socket.socketpair()
        with stream, other, \
             patch.object(peer, 'verify_unit', return_value=actual_group), \
             patch.object(os, 'pidfd_open', side_effect=AssertionError('peer bound by numeric lookup')):
            pins = []
            def get(level, name, *args):
                if name == option:
                    try:
                        pin = stream.getsockopt(level, name, *args)
                    except OSError as exc:
                        if exc.errno != errno.ENOPROTOOPT: raise
                        self.fail('boundary qualification requires a Linux kernel with AF_UNIX SO_PEERPIDFD')
                    pins.append(pin)
                    return pin
                return stream.getsockopt(level, name, *args)
            endpoint = types.SimpleNamespace(getsockopt=get)
            pin = peer.check_peer(endpoint, 'unittest', uid=os.getuid(), gid=os.getgid())
            try:
                self.assertEqual(pins, [pin])
                self.assertEqual(os.readlink(f'/proc/self/fd/{pin}'), 'anon_inode:[pidfd]')
                self.assertFalse(os.get_inheritable(pin))
                self.assertIn(f'Pid:\t{os.getpid()}', Path(f'/proc/self/fdinfo/{pin}').read_text().splitlines())
            finally:
                os.close(pin)

    def test_peer_pin_refuses_when_kernel_option_is_unavailable(self):
        import errno
        unit='omnigenis-ns-offline-1-2.service'
        credentials=peer.CREDS.pack(os.getpid(),os.getuid(),os.getgid())
        unavailable=OSError(errno.ENOPROTOOPT,'socket peer pidfd unavailable')
        endpoint=unittest.mock.Mock()
        endpoint.getsockopt.side_effect=(credentials,unavailable)
        with patch.object(socket,'SO_PEERPIDFD',77,create=True), \
             patch.object(os,'pidfd_open',side_effect=AssertionError('unexpected numeric lookup')):
            with self.assertRaises(OSError) as caught:
                peer.check_peer(endpoint,unit,uid=os.getuid(),gid=os.getgid())
        self.assertIs(caught.exception,unavailable)
        self.assertEqual(endpoint.getsockopt.call_args_list,[
            unittest.mock.call(socket.SOL_SOCKET,socket.SO_PEERCRED,peer.CREDS.size),
            unittest.mock.call(socket.SOL_SOCKET,77)])

    def test_replacement_refusal_starts_retirement_before_pin_rollback(self):
        for failure_at,previous_stamp in (('duplicate',None),('duplicate',32),('old close',None)):
            with self.subTest(failure_at=failure_at,previous_stamp=previous_stamp):
                now=40
                account=supervisor.Accounting(10,500,8192,dict(interval_ns=100,grace_ns=10,reap_ns=20))
                account.previous={1:(11,(0,1,False)),2:(12,(1,2,False))}
                account.active_scan={'attempts':[]}
                scan=types.SimpleNamespace(run=lambda *_:{p:i for p,(_,i) in account.previous.items()},
                                           known=account.previous)
                primary=OSError(24,'pin replacement refused')
                if previous_stamp is not None: primary.refused_ns=previous_stamp
                close_error=OSError(5,'replacement close')
                closed=[]
                def duplicate(fd):
                    if failure_at=='duplicate' and fd==12: raise primary
                    return fd+100
                def close(fd):
                    nonlocal now
                    closed.append(fd)
                    if failure_at=='old close' and fd==11: raise primary
                    now=90
                    if fd==111: raise close_error
                with patch.object(supervisor,'clock',side_effect=lambda:now), \
                     patch.object(supervisor,'Measurement',return_value=scan), \
                     patch.object(os,'dup',side_effect=duplicate), patch.object(os,'close',side_effect=close):
                    with self.assertRaises(OSError) as caught:
                        account.combined(2,lambda:None,False)
                    receipt=account.latch(caught.exception).receipt
                    supervisor.Custody(account).retire(None,None)
                self.assertIs(caught.exception,primary)
                self.assertIs(primary.__cause__,close_error)
                self.assertEqual(closed,[111] if failure_at=='duplicate' else [11,12,111,112])
                start=40 if previous_stamp is None else previous_stamp
                self.assertEqual((receipt['failure_ns'],receipt['retirement']['grace_ns'],
                                  receipt['retirement']['cutoff_ns']),(start,start+10,start+20))
                self.assertEqual(receipt['failure_errno'],24)
                self.assertEqual(receipt['incomplete_scan']['pin_cleanup_errors'],[dict(pid=1,error='OSError',errno=5)])

    def test_retirement_checks_cutoff_before_each_prior_identity_probe(self):
        for stops_after,reused in ((1,False),(2,False),(3,False),(4,False),(None,True),(None,False)):
            with self.subTest(stops_after=stops_after,reused=reused):
                now=20
                account=supervisor.Accounting(10,200,8192,dict(interval_ns=100,grace_ns=5,reap_ns=10,lib=None))
                owner=account.owner
                first,second=owner+1,owner+2
                account.previous={owner:(51,(0,1,False)),first:(52,(owner,2,False)),second:(53,(owner,3,False))}
                child=supervisor.Custody(account)
                child.pid=first
                child.waited=child.set_here=child.wake_eof=child.peer_eof=True
                account.receipt['body_wait4']={'returned_ns':20}
                probes=[]
                def record(kind,pid):
                    nonlocal now
                    probes.append((kind,pid))
                    if len(probes)==stops_after: now=30
                def pinned(fd,pid,*,before=None):
                    record('pin',pid)
                    self.assertEqual(fd,account.previous[pid][0])
                    if pid==owner: return account.previous[pid][1],None
                    raise FileNotFoundError(2,'pin gone')
                def numeric(path,*,follow_symlinks):
                    self.assertFalse(follow_symlinks)
                    record('name',int(path.rsplit('/',1)[1]))
                    if not reused: raise FileNotFoundError(2,'name gone')
                    return object()
                expected=[('pin',owner),('pin',first),('pin',first),('name',first),
                          ('pin',second),('pin',second),('name',second)]
                with patch.object(supervisor,'clock',side_effect=lambda:now), \
                     patch.object(supervisor,'_stat',side_effect=pinned), patch.object(os,'stat',side_effect=numeric), \
                     patch.object(supervisor,'_root_view',return_value=[]), patch.object(supervisor,'_empty_wait',return_value=True), \
                     patch.object(supervisor,'_prctl') as restore, patch.object(supervisor,'_flag',return_value=0):
                    receipt=account.latch(ValueError('original supervision refusal')).receipt
                    if stops_after or reused:
                        reason='shared retirement cutoff exhausted' if stops_after else 'detected numeric PID reuse'
                        with self.assertRaisesRegex(ValueError,reason): child.retire(None,None)
                        self.assertEqual(probes,expected[:stops_after or 4])
                        self.assertEqual(receipt['retirement']['status'],'RETIREMENT_UNCONFIRMED')
                        self.assertTrue(receipt['quarantine'])
                        restore.assert_not_called()
                    else:
                        child.retire(None,None)
                        self.assertEqual(probes,expected)
                        self.assertEqual(receipt['retirement']['status'],'REFUSED_RETIRED')
                        self.assertFalse(receipt['quarantine'])
                        restore.assert_called_once()
                self.assertEqual(receipt['retirement']['cutoff_ns'],30)

    def test_adoptee_pin_cleanup_preserves_retirement_proof_in_supervision_receipt(self):
        custody_type=supervisor.Custody
        owner=os.getpid()
        pid=owner+2
        inode=os.stat_result((0,1,2,1,0,0,0,0,0,0))
        usage=types.SimpleNamespace(ru_maxrss=1,ru_utime=0,ru_stime=0)
        terminal=types.SimpleNamespace(si_pid=pid,si_code=os.CLD_EXITED)
        settings=dict(supervisor.TIMING,cancelled=lambda:None,parent_only_fds=())
        for rejected_proof,failed_closes in ((1,(62,61)),(2,(61,)),(1,()),(None,(62,61)),(None,())):
            with self.subTest(rejected_proof=rejected_proof,failed_closes=failed_closes):
                primary=ValueError('original supervision refusal')
                proof_error=OSError(13,'adoptee identity refused')
                close_errors={fd:OSError(5,'pin close '+str(fd)) for fd in failed_closes}
                proof_calls,closed,reaped=[],[],[]
                def custody(account):
                    child=custody_type(account)
                    child.pid=owner+1
                    child.waited=child.set_here=child.wake_eof=child.peer_eof=True
                    account.cfg.update(lib=None,pid_ns=(2,1))
                    account.receipt['body_wait4']={'returned_ns':20}
                    account.active_scan={'attempts':[]}
                    return child
                def actor(fd,probed_pid,cfg,**kwargs):
                    self.assertEqual((fd,probed_pid,kwargs['retirement']),(61,pid,True))
                    proof_calls.append(probed_pid)
                    if len(proof_calls)==rejected_proof: raise proof_error
                def close(fd):
                    closed.append(fd)
                    if fd in close_errors: raise close_errors[fd]
                def wait(probed_pid,flags):
                    self.assertEqual(probed_pid,pid)
                    reaped.append(pid)
                    return pid,0,usage
                with supervisor.ExitStack() as fixtures:
                    for key,value in (('_invoked_by',None),('clock',lambda:20),('Custody',custody),
                            ('_root_view',lambda *args,**kwargs:[] if reaped else [pid]),
                            ('_empty_wait',lambda:bool(reaped)),('_prctl',lambda *args:None),
                            ('_flag',lambda *args:0),('_pidfd_name',lambda *args:None),
                            ('_stat',lambda *args:((owner,2,False),None)),('_actor',actor)):
                        fixtures.enter_context(patch.object(supervisor,key,value))
                    fixtures.enter_context(patch.object(supervisor.Accounting,'sample',side_effect=primary))
                    for name,value in (('open',lambda *args:61),('pidfd_open',lambda *args:62),
                            ('stat',lambda *args,**kwargs:inode),('fstat',lambda fd:inode),
                            ('waitid',lambda *args:terminal),('wait4',wait),('close',close)):
                        fixtures.enter_context(patch.object(os,name,value))
                    with self.assertRaises(supervisor.SupervisionError) as caught:
                        supervisor.supervise(lambda _:None,entry_ns=10,deadline_ns=10**10,rss_limit=8192,settings=settings)
                receipt=caught.exception.receipt
                self.assertIs(caught.exception.__cause__,primary)
                self.assertEqual(receipt['failure'],'ValueError: original supervision refusal')
                self.assertEqual(receipt['failure_ns'],20)
                retirement=receipt['retirement']
                self.assertEqual(closed,[62,61])
                self.assertEqual(reaped,[] if rejected_proof else [pid])
                self.assertEqual(len(retirement['adoptees']),0 if rejected_proof==1 else 1)
                reason=proof_error if rejected_proof else next(iter(close_errors.values()),None)
                secondary=failed_closes if rejected_proof else failed_closes[1:]
                expected_cleanup=['secondary: '+repr(close_errors[fd]) for fd in secondary]
                if rejected_proof:
                    expected_cleanup.append('secondary: '+repr(ValueError('remaining direct child debt')))
                if reason is not None:
                    self.assertEqual((retirement['error'],retirement['errno']),(str(reason),reason.errno))
                    self.assertEqual(retirement['status'],'RETIREMENT_UNCONFIRMED')
                    self.assertTrue(retirement['quarantine'])
                    expected_cleanup.append('retirement: '+repr(reason))
                else:
                    self.assertEqual(retirement['status'],'REFUSED_RETIRED')
                    self.assertFalse(retirement['quarantine'])
                self.assertEqual(receipt['cleanup'],expected_cleanup)
                self.assertNotIn('pin_cleanup_errors',receipt['incomplete_scan'])

    def test_publisher_pipe_closes_preserve_timeout_and_both_cleanup_results(self):
        expired=subprocess.TimeoutExpired(['fixture publisher'],1)
        cancelled=KeyboardInterrupt()
        for failure in (expired,cancelled,None):
            with self.subTest(failure=type(failure).__name__):
                proc=unittest.mock.Mock(pid=123,returncode=0)
                closed=[]
                errors={name:OSError(5,name) for name in ('stdout','stderr')}
                def close(name):
                    closed.append(name)
                    raise errors[name]
                proc.stdout.close.side_effect=lambda:close('stdout')
                proc.stderr.close.side_effect=lambda:close('stderr')
                proc.communicate.side_effect=failure
                proc.communicate.return_value=(b'report',b'')
                if failure is expired:
                    with self.isolated_pair_observer() as (out,_,approved,run), \
                         patch.object(pair.subprocess,'Popen',return_value=proc) as launch:
                        root=out/'pair-scratch-ns-1-2'
                        with self.assertRaisesRegex(RuntimeError,'publisher timed out') as stopped:
                            run(root,approved)
                        primary=stopped.exception.__cause__
                        self.assertIsInstance(primary,TimeoutError)
                        self.assertIs(primary.__cause__,expired)
                        detail=json.loads((root/'refusal-before.json').read_bytes())
                        self.assertIn('publisher timeout',detail['refusal'])
                        self.assertIs(detail['admission'],False)
                        self.assertEqual(detail['cleanup'],['publisher stdout close failed: OSError',
                                                            'publisher stderr close failed: OSError'])
                        self.assertFalse((root/'before-full.json').exists())
                        launch.assert_called_once()
                    proc.kill.assert_called_once_with()
                    proc.wait.assert_called_once_with(timeout=1)
                else:
                    with self.assertRaises(BaseException) as stopped:
                        pair.capture_publisher(proc)
                    self.assertIs(stopped.exception,cancelled if failure is cancelled else errors['stdout'])
                    expected=['publisher stderr close failed: OSError']
                    if failure is cancelled: expected.insert(0,'publisher stdout close failed: OSError')
                    self.assertEqual(stopped.exception.__notes__,expected)
                self.assertEqual(closed,['stdout','stderr'])

    def test_interrupted_publisher_is_killed_and_reaped_within_bound(self):
        for failures in ((),('kill',),('reap',),('kill','reap')):
            with self.subTest(failures=failures):
                proc=unittest.mock.Mock(returncode=None)
                primary=KeyboardInterrupt()
                events=[]
                proc.communicate.side_effect=primary
                def cleanup(name):
                    events.append(name)
                    if name in failures: raise OSError(name)
                proc.kill.side_effect=lambda:cleanup('kill')
                proc.wait.side_effect=lambda timeout:cleanup('reap')
                proc.stdout.close.side_effect=lambda:cleanup('stdout')
                proc.stderr.close.side_effect=lambda:cleanup('stderr')
                with self.assertRaises(KeyboardInterrupt) as stopped:
                    pair.capture_publisher(proc,timeout=.1,reap_timeout=.2)
                self.assertIs(stopped.exception,primary)
                self.assertEqual(events,['kill','reap','stdout','stderr'])
                proc.wait.assert_called_once_with(timeout=.2)
                self.assertEqual(getattr(primary,'__notes__',[]),
                                 ['publisher '+name+' failed: OSError' for name in failures])

    def test_pair_owns_launch_interrupt_and_does_not_retire_a_waited_reader_again(self):
        for when in ('launch','already waited'):
            with self.subTest(when=when), self.isolated_pair_observer() as (out,_,approved,run):
                proc=unittest.mock.Mock(pid=123,returncode=None)
                primary=KeyboardInterrupt()
                def interrupt(signum,frame):
                    raise primary
                def launch(*args,**kwargs):
                    if when=='launch':
                        signal.raise_signal(signal.SIGINT)
                    return proc
                def communicate(*,timeout):
                    self.assertEqual(when,'already waited')
                    proc.returncode=0
                    signal.raise_signal(signal.SIGINT)
                    self.fail('SIGINT was not delivered during capture')
                proc.communicate.side_effect=communicate
                previous=signal.signal(signal.SIGINT,interrupt)
                mask=signal.pthread_sigmask(signal.SIG_UNBLOCK,{signal.SIGINT})
                try:
                    root=out/'pair-scratch-ns-1-2'
                    with patch.object(pair.subprocess,'Popen',side_effect=launch) as start, \
                         self.assertRaises(KeyboardInterrupt) as stopped:
                        run(root,approved)
                    self.assertIs(stopped.exception,primary)
                    self.assertNotIn(signal.SIGINT,signal.pthread_sigmask(signal.SIG_BLOCK,()))
                    start.assert_called_once()
                    if when=='launch':
                        proc.communicate.assert_not_called()
                        proc.kill.assert_called_once_with()
                        proc.wait.assert_called_once_with(timeout=1)
                    else:
                        proc.kill.assert_not_called()
                        proc.wait.assert_not_called()
                    proc.stdout.close.assert_called_once_with()
                    proc.stderr.close.assert_called_once_with()
                    self.assertFalse(list(root.glob('*-observation.json')))
                finally:
                    signal.pthread_sigmask(signal.SIG_SETMASK,mask)
                    signal.signal(signal.SIGINT,previous)

    def test_publisher_wait_uses_original_cutoff_across_launch_and_communication(self):
        for launched_seconds,returns_at_cutoff,waits in ((0,False,[122]),(3,False,[119]),
                (3,True,[119]),(122,False,[]),(125,False,[])):
            with self.subTest(launch=launched_seconds,late_return=returns_at_cutoff), \
                 self.isolated_pair_observer() as (out,_,approved,run):
                now=1_000_000_000
                cutoff=now+122_000_000_000
                proc=unittest.mock.Mock(pid=123,returncode=0)
                def launch(*args,**kwargs):
                    nonlocal now
                    now+=launched_seconds*1_000_000_000
                    return proc
                def communicate(*,timeout):
                    nonlocal now
                    if returns_at_cutoff:
                        now=cutoff
                        return b'report',b''
                    raise subprocess.TimeoutExpired(['fixture publisher'],timeout)
                proc.communicate.side_effect=communicate
                with patch.object(pair.time,'monotonic_ns',side_effect=lambda:now), \
                     patch.object(pair.subprocess,'Popen',side_effect=launch) as start:
                    root=out/'pair-scratch-ns-1-2'
                    with self.assertRaisesRegex(RuntimeError,'publisher timed out'):
                        run(root,approved)
                    self.assertEqual([c.kwargs['timeout'] for c in proc.communicate.call_args_list],waits)
                    proc.kill.assert_called_once_with()
                    proc.wait.assert_called_once_with(timeout=1)
                    start.assert_called_once()
                    self.assertIs(json.loads((root/'refusal-before.json').read_bytes())['admission'],False)

    def test_pair_checks_the_recorded_return_after_closing_the_publisher_pipes(self):
        for offset in (-1,0,1):
            with self.subTest(offset=offset), self.isolated_pair_observer() as (out,_,approved,run):
                root=out/'pair-scratch-ns-1-2'
                cutoff=100+pair.READER_CUTOFF_NS
                proc=unittest.mock.Mock(pid=123,returncode=0)
                proc.communicate.return_value=(b'report',b'')
                closed=False
                def finish_close():
                    nonlocal closed
                    closed=True
                proc.stderr.close.side_effect=finish_close
                with patch.object(pair.time,'monotonic_ns',side_effect=lambda:cutoff+offset if closed else 100), \
                     patch.object(pair.subprocess,'Popen',return_value=proc) as launch, \
                     patch.object(pair,'verify',side_effect=ValueError('timely fixture reached verification')) as verify:
                    with self.assertRaisesRegex(RuntimeError,'verification refused' if offset<0 else 'publisher timed out'):
                        run(root,approved)
                    if offset<0:
                        verify.assert_called_once()
                        _,obs,exp=verify.call_args.args
                        self.assertEqual((obs['returned'],exp['cutoff']),(cutoff-1,cutoff))
                    else:
                        verify.assert_not_called()
                        refusal=json.loads((root/'refusal-before.json').read_bytes())
                        self.assertIs(refusal['admission'],False)
                        self.assertIn('cutoff',refusal['refusal'])
                    launch.assert_called_once()
                    proc.kill.assert_not_called()
                    self.assertFalse((root/'before-observation.json').exists())

    def test_pair_refuses_ignored_sigchld_before_reader_launch(self):
        with self.isolated_pair_observer() as (out,_,approved,run), \
             patch.object(pair.signal,'getsignal',return_value=signal.SIG_IGN), \
             patch.object(pair.subprocess,'Popen',side_effect=AssertionError('unexpected reader launch')) as launch:
            root=out/'pair-scratch-ns-1-2'
            with self.assertRaisesRegex(RuntimeError,'SIGCHLD'):
                run(root,approved)
            receipt=json.loads((root/'refusal-before.json').read_bytes())
            self.assertIs(receipt['admission'],False)
            self.assertEqual(receipt['role'],'before')
            self.assertIn('SIGCHLD',receipt['refusal'])
            self.assertFalse((root/'before-observation.json').exists())
            launch.assert_not_called()

    def test_pair_refuses_noncanonical_scratch_before_creation_or_launch(self):
        with self.isolated_pair_observer() as (out,_,approved,run):
            with patch.object(pair.subprocess,'Popen',side_effect=AssertionError('unexpected reader launch')) as start:
                for name in ('pair-scratch-ns-recheck-1-2','pair-scratch-ns-1-3'):
                    with self.subTest(name=name):
                        root=out/name
                        with self.assertRaisesRegex(RuntimeError,'invalid fresh scratch directory'):
                            run(root,approved)
                        self.assertFalse(root.exists())
                start.assert_not_called()

class LedgerProof(unittest.TestCase):
    @contextmanager
    def paired_ledger(self):
        run='a'*64; unit='omnigenis-ns-offline-1-2.service'
        with tempfile.TemporaryDirectory() as d, patch.object(verifier.m,'native_identity',return_value={'test':1}):
            root=Path(d); broker=dict(run_id=run,worker_unit=unit,admission=False,broker_phases=[])
            def store(p,obj,*,producer_path=None):
                raw=json.dumps(obj).encode(); p.write_bytes(raw)
                return dict(path=str(producer_path if producer_path is not None else p),bytes=len(raw),sha256=hashlib.sha256(raw).hexdigest())
            endpoint='/repos/drhudsonandrade/OmniGenis/pulls/208'
            raw_a=b'{"id": 208}'; raw_b=b'{"id":208}'
            ns=os.stat('/proc/self/ns/pid')
            names=('reader','supervisor','config','base_replay','group_replay')
            inputs={name:hashlib.sha256(name.encode()).hexdigest() for name in names}
            self.assertEqual(json.loads(raw_a),json.loads(raw_b))
            for i,role in enumerate(('before','after'),1):
                started=300_000_000_000*i
                boot=started+1
                cap=root/('capture-'+role);cap.mkdir()
                d1=dict(endpoint=endpoint,method='GET',query=None,pagination=None,response=json.loads(raw_a),public_write=False)
                producer=Path('/run/ogn-stage2-output/pair-scratch-ns-1-2')/cap.name
                refs=[]
                for seq in (1,2):
                    name=f'NATIVE_{seq:03d}.json'
                    refs.append(store(cap/name,d1,producer_path=producer/name))
                snap=store(cap/'QUALIFIED_SNAPSHOT.json',dict(evidence_sha256=verifier.m.digest({'test':1}),
                    pagination_complete=True,native_transports=refs,raw_transport_sha256=[verifier.sha(raw_a)]*2),
                    producer_path=producer/'QUALIFIED_SNAPSHOT.json')
                entry,deadline=boot+1,boot+pair.WALL
                full=store(root/(role+'-full.json'),dict(role=role,tx=run,boot=boot,entry=entry,deadline=deadline,
                    snapshot=snap,record=dict(entry_ns=entry,deadline_ns=deadline,entry_custody=dict(pid_ns=[ns.st_dev,ns.st_ino]),
                                              custody_confirmation=dict(no_debt=True))))
                store(root/(role+'-observation.json'),dict(role=role,tx=run,worker_unit=unit,lock=[3,4],inputs=inputs,
                    started=started,returned=started+5,sha256=full['sha256'],exit=0,waited=True,lease_held=True))
                row=dict(argv_sha256=verifier.m.digest([endpoint,'--method','GET']),response_sha256=verifier.m.digest(json.loads(raw_a)),
                         raw_sha256=verifier.sha(raw_a))
                broker['broker_phases'].append(dict(role=role,requests=[row.copy(),row.copy()]))
            def check(x):return verifier.verify(root,x,run_id=run,worker_unit=unit)
            yield root,broker,store,check,raw_b

    def test_public_verifier_rejects_different_valid_namespaces_across_phases(self):
        with self.paired_ledger() as (root,broker,store,check,_):
            self.assertEqual(check(broker)[0],[2,2])
            full=root/'after-full.json'
            observation=root/'after-observation.json'
            after=json.loads(full.read_bytes())
            observed=json.loads(observation.read_bytes())
            device,inode=after['record']['entry_custody']['pid_ns']
            after['record']['entry_custody']['pid_ns']=[device,inode+1]
            observed['sha256']=store(full,after)['sha256']
            store(observation,observed)
            with self.assertRaisesRegex(ValueError,'^PID namespace differs between phases$'):
                check(broker)

    def test_verifier_reads_and_compares_pid_namespace_metadata(self):
        # Observe lookups on the ordinary positive fixture, preserving all decoded values.
        loads=json.loads
        visited=[]
        class ObservedCustody(dict):
            def __init__(self,values,role):
                super().__init__(values)
                self.role=role
            def __getitem__(self,key):
                if key=='pid_ns': visited.append(self.role)
                return super().__getitem__(key)
            def get(self,key,default=None):
                if key=='pid_ns': visited.append(self.role)
                return super().get(key,default)
        def observe(*args,**kwargs):
            data=loads(*args,**kwargs)
            if isinstance(data,dict) and 'record' in data:
                record=data['record']
                record['entry_custody']=ObservedCustody(record['entry_custody'],data['role'])
            return data
        with self.paired_ledger() as (_,broker,_,check,_), patch.object(json,'loads',side_effect=observe):
            self.assertEqual(check(broker)[0],[2,2])
        self.assertEqual(set(visited),{'before','after'})

        # Exercise invalid and differing metadata in isolation.
        identity=[5,1001]
        self.assertEqual(verifier.paired_pid_namespace(dict(pid_ns=identity),identity),identity)
        for value in (None,[],[1],[1,2,3],['5',1001],[True,1001],[-1,1001],[5,False],[5,0]):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError,'invalid PID namespace'):
                verifier.paired_pid_namespace(dict(pid_ns=value),None)
        for custody in (None,{},[]):
            with self.subTest(custody=custody), self.assertRaisesRegex(ValueError,'invalid PID namespace'):
                verifier.paired_pid_namespace(custody,None)
        for other in ([6,1001],[5,1002]):
            with self.subTest(other=other), self.assertRaisesRegex(ValueError,'differs between phases'):
                verifier.paired_pid_namespace(dict(pid_ns=other),identity)

    def test_verifier_checks_lock_identity_shape_in_each_phase(self):
        with self.paired_ledger() as (root,broker,store,check,_):
            paths=[root/(role+'-observation.json') for role in ('before','after')]
            originals=[json.loads(p.read_bytes()) for p in paths]
            self.assertEqual(check(broker)[0],[2,2])
            for indexes in ((0,),(1,),(0,1)):
                for lock in (None,[],[3],[3,4,5],[True,4],[3,'4'],[-1,4],{}):
                    with self.subTest(indexes=indexes,lock=lock):
                        for i,path in enumerate(paths):
                            obs=originals[i].copy()
                            if i in indexes:
                                obs['lock']=lock
                            store(path,obs)
                        with self.assertRaisesRegex(ValueError,'invalid lock identity'):
                            check(broker)
            store(paths[0],originals[0])
            store(paths[1],dict(originals[1],lock=[3,5]))
            with self.assertRaisesRegex(ValueError,'broken pairing'):
                check(broker)

    def test_native_reference_binds_producer_path_and_relocated_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            local=Path(directory)
            producer_root=Path('/run/ogn-stage2-output/pair-scratch-ns-1-2')
            for role,other in (('before','after'),('after','before')):
                capture=local/('capture-'+role)
                capture.mkdir()
                producer=producer_root/capture.name
                for seq in (1,2):
                    name=f'NATIVE_{seq:03d}.json'
                    doc=dict(sequence=seq,role=role)
                    payload=json.dumps(doc).encode()
                    (capture/name).write_bytes(payload)
                    ref=dict(path=str(producer/name),bytes=len(payload),sha256=verifier.sha(payload))
                    self.assertEqual(verifier.read_native(capture,producer,seq,ref),doc)
                    for wrong in (producer_root/('capture-'+other)/name,
                                  producer_root.parent/'pair-scratch-ns-2-1'/capture.name/name,
                                  producer/f'NATIVE_{3-seq:03d}.json',capture/name,Path(name)):
                        with self.subTest(role=role,seq=seq,path=wrong), self.assertRaisesRegex(ValueError,'native receipt path'):
                            verifier.read_native(capture,producer,seq,dict(ref,path=str(wrong)))
                    for wrong in (dict(bytes=len(payload)-1),dict(bytes=float(len(payload))),dict(sha256='0'*64)):
                        with self.subTest(role=role,seq=seq,metadata=wrong), self.assertRaisesRegex(ValueError,'transport bytes'):
                            verifier.read_native(capture,producer,seq,dict(ref,**wrong))

    def test_verifier_reads_relocated_snapshot_and_native_artifacts_with_receipt_bounds(self):
        with self.paired_ledger() as (root,broker,store,check,_):
            capture=root/'capture-after'
            snapshot=capture/'QUALIFIED_SNAPSHOT.json'
            native=capture/'NATIVE_001.json'
            payloads={path:path.read_bytes() for path in (snapshot,native)}
            calls={path:[] for path in payloads}
            surplus=False
            real_open=Path.open
            @contextmanager
            def observe(path):
                def read(size=-1):
                    calls[path].append(size)
                    self.assertEqual(size,len(payloads[path])+1)
                    return payloads[path]+(b' ' if path==native and surplus else b'')
                yield types.SimpleNamespace(read=read)
            def open_file(path,*args,**kwargs):
                return observe(path) if path in payloads else real_open(path,*args,**kwargs)
            with patch.object(Path,'open',open_file):
                self.assertEqual(check(broker)[0],[2,2])
                self.assertEqual(calls,{path:[len(raw)+1] for path,raw in payloads.items()})
                surplus=True
                with self.assertRaisesRegex(ValueError,'transport bytes differ'):
                    check(broker)
            record=json.loads(payloads[snapshot])
            full=root/'after-full.json'
            observed=root/'after-observation.json'
            report=json.loads(full.read_bytes())
            obs=json.loads(observed.read_bytes())
            # Rebind the containing snapshot so verification reaches the native size check.
            for invalid in (0,True,verifier.m.MAX_JSON+1):
                with self.subTest(declared=invalid):
                    record['native_transports'][0]['bytes']=invalid
                    report['snapshot']=store(snapshot,record,producer_path=report['snapshot']['path'])
                    obs['sha256']=store(full,report)['sha256']
                    store(observed,obs)
                    def reject_open(path,*args,**kwargs):
                        self.assertNotEqual(path,native,'opened native artifact with an invalid declared size')
                        return real_open(path,*args,**kwargs)
                    with patch.object(Path,'open',reject_open), self.assertRaisesRegex(ValueError,'transport bytes'):
                        check(broker)

    def test_verifier_bounds_the_relocated_snapshot_read_before_hashing(self):
        with self.paired_ledger() as (root,broker,store,check,_):
            snapshot=root/'capture-after'/'QUALIFIED_SNAPSHOT.json'
            full=root/'after-full.json'
            observation=root/'after-observation.json'
            report=json.loads(full.read_bytes())
            obs=json.loads(observation.read_bytes())
            declared=report['snapshot']['bytes']
            requested=[]
            original_open=Path.open
            @contextmanager
            def snapshot_stream():
                def read(size=-1):
                    requested.append(size)
                    self.assertEqual(size,declared+1)
                    return b'x'*size
                yield types.SimpleNamespace(read=read)
            def open_file(path,*args,**kwargs):
                return snapshot_stream() if path==snapshot else original_open(path,*args,**kwargs)
            self.assertEqual(check(broker)[0],[2,2])
            with patch.object(Path,'open',open_file):
                with self.assertRaisesRegex(ValueError,'snapshot not bound'):
                    check(broker)
                self.assertEqual(requested,[declared+1])
                report['snapshot']['bytes']=(16<<20)+1
                obs['sha256']=store(full,report)['sha256']
                store(observation,obs)
                with self.assertRaisesRegex(ValueError,'invalid snapshot size'):
                    check(broker)
                self.assertEqual(requested,[declared+1])

    def test_verifier_binds_snapshot_path_to_source_unit_and_phase(self):
        with self.paired_ledger() as (root,broker,store,check,_):
            self.assertEqual(check(broker)[0],[2,2])
            for role,other in (('before','after'),('after','before')):
                full=root/(role+'-full.json')
                observation=root/(role+'-observation.json')
                report=json.loads(full.read_bytes())
                obs=json.loads(observation.read_bytes())
                path=report['snapshot']['path']
                for wrong in (None,path.replace('capture-'+role,'capture-'+other),
                              path.replace('ns-1-2','ns-1-3'),path.replace('QUALIFIED_', ''),
                              str(root/('capture-'+role)/'QUALIFIED_SNAPSHOT.json')):
                    with self.subTest(role=role,path=wrong):
                        snapshot=dict(report['snapshot'],path=wrong)
                        digest=store(full,dict(report,snapshot=snapshot))['sha256']
                        store(observation,dict(obs,sha256=digest))
                        with self.assertRaisesRegex(ValueError,'snapshot receipt path'):
                            check(broker)
                store(full,report)
                store(observation,obs)

    def test_source_identity_requires_five_matching_canonical_digests(self):
        with self.paired_ledger() as (root,broker,store,check,_):
            paths=[root/(role+'-observation.json') for role in ('before','after')]
            observations=[json.loads(path.read_bytes()) for path in paths]
            pins=observations[0]['inputs']
            self.assertEqual(check(broker)[0],[2,2])
            for name,changes in (
                ('empty map',dict(inputs={})), ('missing field',{}), ('list',dict(inputs=list(pins))),
                ('missing key',dict(inputs={k:v for k,v in pins.items() if k!='config'})),
                ('extra key',dict(inputs=dict(pins,extra=pins['reader']))),
                ('uppercase',dict(inputs=dict(pins,reader='A'*64))),
                ('short',dict(inputs=dict(pins,supervisor='1'*63))),
                ('nonhex',dict(inputs=dict(pins,base_replay='z'*64))),
                ('nonstring',dict(inputs=dict(pins,group_replay=None))),
            ):
                with self.subTest(case=name):
                    for path,observation in zip(paths,observations):
                        changed=observation.copy()
                        del changed['inputs']
                        store(path,dict(changed,**changes))
                    with self.assertRaisesRegex(ValueError,'invalid source identity'):
                        check(broker)
            store(paths[0],observations[0])
            store(paths[1],dict(observations[1],inputs={}))
            with self.assertRaisesRegex(ValueError,'invalid source identity'):
                check(broker)
            store(paths[1],dict(observations[1],inputs=dict(pins,reader=pins['config'])))
            with self.assertRaisesRegex(ValueError,'broken pairing'):
                check(broker)

    def test_nonce_boolean_and_exact_original_bytes(self):
        with self.paired_ledger() as (root,broker,store,check,raw_b):
            self.assertEqual(check(broker)[0],[2,2])
            for role in ('before','after'):
                path=root/(role+'-observation.json')
                original=json.loads(path.read_bytes())
                for changes in ({'started':original['returned']+1},{'returned':False},{'started':-1}):
                    with self.subTest(role=role,changes=changes):
                        store(path,dict(original,**changes))
                        with self.assertRaisesRegex(ValueError,'observation interval'):
                            check(broker)
                store(path,original)
            fake=copy.deepcopy(broker);fake['broker_phases'][1]['requests'][0]['raw_sha256']=verifier.sha(raw_b)
            with self.assertRaisesRegex(ValueError,'relay and collector'):check(fake)
            fake=copy.deepcopy(broker);fake['run_id']='b'*64
            with self.assertRaisesRegex(ValueError,'run identity'):check(fake)
            fake=copy.deepcopy(broker);fake['worker_unit']='omnigenis-ns-offline-1-3.service'
            with self.assertRaisesRegex(ValueError,'run identity'):check(fake)
            p=root/'after-observation.json'; v=json.loads(p.read_bytes());v['waited']=1; store(p,v)
            with self.assertRaisesRegex(ValueError,'publisher evidence'):check(broker)

    def test_publisher_clock_matches_each_observation(self):
        with self.paired_ledger() as (root,broker,store,check,_):
            for role in ('before','after'):
                report_path=root/(role+'-full.json')
                observation_path=root/(role+'-observation.json')
                report=json.loads(report_path.read_bytes())
                observation=json.loads(observation_path.read_bytes())
                start=observation['started']
                cutoff=start+122_000_000_000
                def replay(changed_report,changed_observation):
                    updated=dict(report,**changed_report)
                    updated['record']=dict(report['record'],entry_ns=updated['entry'],deadline_ns=updated['deadline'])
                    ref=store(report_path,updated)
                    store(observation_path,dict(observation,sha256=ref['sha256'],**changed_observation))
                    return check(broker)
                for boot in (start,cutoff-pair.WALL):
                    with self.subTest(role=role,valid_boot=boot):
                        self.assertEqual(replay(dict(boot=boot,entry=boot,deadline=boot+pair.WALL),
                                                dict(returned=boot+1))[0],[2,2])
                # Only the first phase can start at zero without also breaking phase ordering.
                if role == 'before':
                    early_report = dict(boot=1, entry=2, deadline=1+pair.WALL)
                    self.assertEqual(replay(early_report, dict(started=1, returned=3))[0], [2,2])
                    with self.assertRaisesRegex(ValueError,'observation interval'):
                        replay(early_report, dict(started=0, returned=3))
                for reason,inner,outer in (
                    ('boot before start',dict(boot=start-1,deadline=start-1+pair.WALL),{}),
                    ('entry before boot',dict(entry=start),{}),
                    ('entry at return',dict(entry=observation['returned']),{}),
                    ('return at deadline',{},dict(returned=report['deadline'])),
                    ('wall duration',dict(deadline=report['deadline']-1),{}),
                    ('beyond cutoff',dict(boot=cutoff+1-pair.WALL,entry=cutoff+1-pair.WALL,deadline=cutoff+1),
                                     dict(returned=cutoff+2-pair.WALL)),
                    ('noninteger boot',dict(boot=float(report['boot'])),{}),
                    ('noninteger entry',dict(entry=float(report['entry'])),{}),
                    ('noninteger deadline',dict(deadline=float(report['deadline'])),{}),
                ):
                    with self.subTest(role=role,reason=reason), self.assertRaisesRegex(ValueError,'observation interval'):
                        replay(inner,outer)
                replay({},{})

    def test_supervisor_clocks_match_publisher_in_each_phase(self):
        with self.paired_ledger() as (root,broker,store,check,_):
            for role in ('before','after'):
                report_path=root/(role+'-full.json')
                observation_path=root/(role+'-observation.json')
                report=json.loads(report_path.read_bytes())
                observation=json.loads(observation_path.read_bytes())
                def replay(record):
                    ref=store(report_path,dict(report,record=record))
                    store(observation_path,dict(observation,sha256=ref['sha256']))
                    return check(broker)
                original=report['record']
                for field in ('entry_ns','deadline_ns'):
                    value=original[field]
                    for case,replacement in (('missing',{}),('mismatch',{field:value+1}),
                            ('equal float',{field:float(value)}),('boolean',{field:True})):
                        with self.subTest(role=role,field=field,case=case):
                            changed=original.copy()
                            del changed[field]
                            changed.update(replacement)
                            with self.assertRaisesRegex(ValueError,'supervisor clocks differ'):
                                replay(changed)
                self.assertEqual(replay(original)[0],[2,2])

class SecondPhaseWait(unittest.TestCase):
    def test_phase_accepts_populated_eof_only_before_deadline(self):
        args=['/repos/drhudsonandrade/OmniGenis/pulls/208','--method','GET']
        request=json.dumps(dict(api_args=args,timeout_s=1)).encode()
        reply='{"id":208}'
        for eof_time in (99.999,100.0,100.001):
            with self.subTest(eof_time=eof_time):
                now=99.9
                server,client=socket.socketpair()
                pin,worker=socket.socketpair()
                class TimedStream(socket.socket):
                    def recv(self,size,flags=0):
                        nonlocal now
                        data=super().recv(size,flags)
                        if flags==socket.MSG_PEEK and data==b'':
                            now=eof_time
                            worker.close()
                        return data
                with server,client,pin,worker,TimedStream(fileno=server.detach()) as stream:
                    client.sendall(channel.HEADER.pack(1,len(request))+request)
                    client.shutdown(socket.SHUT_WR)
                    with patch.object(read_broker.time,'monotonic',side_effect=lambda:now), \
                         patch.object(read_broker,'restricted_gh',side_effect=lambda projection,invoke:invoke):
                        def phase():
                            return read_broker.phase(stream,pin,end=100.0,invoke=lambda *a,**kw:reply)
                        if eof_time<100:
                            self.assertEqual(phase(),[read_broker.ledger_entry([str(read_broker.tr.GH),'api',*args],reply)])
                        else:
                            with self.assertRaisesRegex(ValueError,'live relay phase elapsed'):
                                phase()

    def test_missing_worker_stops_before_accept(self):
        listener=types.SimpleNamespace(settimeout=lambda _ :self.fail('attempted accept'))
        retired=unittest.mock.Mock(side_effect=ValueError('worker retired'))
        with patch.object(peer.time,'monotonic',return_value=100.0), self.assertRaisesRegex(ValueError,'worker retired'):
            peer.accept_one(listener,'omnigenis-ns-offline-1-2.service',101.0,alive=retired)
        retired.assert_called_once_with()

    def test_accept_deadline_survives_both_handle_close_failures(self):
        unit = 'omnigenis-ns-offline-1-2.service'
        for expired, pin_error, stream_error in ((False, False, False), (True, False, False),
                                                  (True, True, False), (True, False, True), (True, True, True)):
            with self.subTest(expired=expired, pin=pin_error, stream=stream_error):
                events = []
                def close_pin(fd):
                    self.assertEqual(fd, 51)
                    events.append('pin')
                    if pin_error: raise OSError('pin close')
                def close_stream():
                    events.append('stream')
                    if stream_error: raise PermissionError('stream close')
                stream = types.SimpleNamespace(close=close_stream)
                listener = unittest.mock.Mock()
                listener.accept.return_value = (stream, None)
                clocks = [0., .1, 1. if expired else .9]
                with patch.object(peer.time, 'monotonic', side_effect=clocks), \
                     patch.object(peer, 'check_peer', return_value=51), patch.object(os, 'close', side_effect=close_pin):
                    if not expired:
                        self.assertEqual(peer.accept_one(listener, unit, 1.), (stream, 51))
                        self.assertEqual(events, [])
                        continue
                    with self.assertRaisesRegex(ValueError, 'relay accept deadline after peer validation') as failed:
                        peer.accept_one(listener, unit, 1.)
                self.assertEqual(events, ['pin', 'stream'])
                notes = (['accepted peer pin close failed: OSError'] if pin_error else [])
                if stream_error: notes.append('accepted stream close failed: PermissionError')
                self.assertEqual(getattr(failed.exception, '__notes__', []), notes)

        for case in ('timely', 'close only', 'validation and close'):
            with self.subTest(validation=case), supervisor.ExitStack() as mocks:
                primary, close_error = OSError(5, 'peer cgroup read'), PermissionError('peer cgroup close')
                closed = []
                def close(fd):
                    closed.append(fd)
                    if fd == 62 and case != 'timely': raise close_error
                stream = unittest.mock.Mock()
                stream.getsockopt.side_effect = [peer.CREDS.pack(22,1000,1000),51]
                listener = unittest.mock.Mock()
                listener.accept.return_value = (stream, None)
                mocks.enter_context(patch.object(socket, 'SO_PEERPIDFD', 77, create=True))
                mocks.enter_context(patch.object(peer.select, 'select', return_value=([],[],[])))
                mocks.enter_context(patch.object(peer.time, 'monotonic', return_value=.5))
                mocks.enter_context(patch.object(os, 'open', side_effect=[61,62]))
                mocks.enter_context(patch.object(os, 'close', side_effect=close))
                mocks.enter_context(patch.object(os, 'read', side_effect=primary if case=='validation and close' else None,
                                                 return_value=peer.verify_unit(unit).encode('ascii')))
                if case == 'timely':
                    self.assertEqual(peer.accept_one(listener,unit,1.), (stream,51))
                    self.assertEqual(closed,[62,61])
                    stream.close.assert_not_called()
                else:
                    expected = close_error if case == 'close only' else primary
                    with self.assertRaises(type(expected)) as failed: peer.accept_one(listener,unit,1.)
                    self.assertIs(failed.exception, expected)
                    self.assertEqual(getattr(expected,'__notes__',[]),
                                     ['peer cgroup file close failed: PermissionError'] if case=='validation and close' else [])
                    self.assertEqual(closed,[62,61,51])
                    stream.close.assert_called_once_with()

    def test_connect_refusal_survives_preclient_stream_close(self):
        import stat
        import struct
        import stage2_postgrant_relay_v2 as transport
        path = '/run/ogn-stage2-relay-1-2/bridge.sock'
        directory = types.SimpleNamespace(st_mode=stat.S_IFDIR|0o711, st_uid=0)
        node = types.SimpleNamespace(st_mode=stat.S_IFSOCK|0o600, st_uid=1000, st_dev=1, st_ino=2)
        for case in ('success', 'close only', 'timeout', 'timeout and close', 'setup and close'):
            with self.subTest(case=case), supervisor.ExitStack() as mocks:
                primary = KeyboardInterrupt('client setup') if case == 'setup and close' else TimeoutError('connect')
                cleanup = PermissionError('stream close')
                stream = unittest.mock.Mock(family=socket.AF_UNIX)
                stream.getsockopt.side_effect = lambda _,op,*args: (struct.pack('3i', 22, 0, 0)
                        if op == socket.SO_PEERCRED else socket.SOCK_STREAM)
                if 'timeout' in case: stream.connect.side_effect = primary
                if case == 'setup and close': stream.setblocking.side_effect = primary
                if 'close' in case: stream.close.side_effect = cleanup
                mocks.enter_context(patch.object(os, 'stat', side_effect=lambda p,**kw: node if p == path else directory))
                mocks.enter_context(patch.object(socket, 'socket', return_value=stream))
                query = mocks.enter_context(patch.object(channel.Client, 'query', return_value='reply'))
                relay = transport.PostGrantRelay(
                    lambda **kw: transport.connect_unix(path, expected_uid=1000, listener_uid=0, **kw),
                    gh='gh', admit=lambda _:None, check=lambda:None, deadline=time.monotonic()+30)
                def call(): return relay(['gh','api','test'], cwd=None, timeout=4, env={})
                if case in ('success','close only'):
                    self.assertEqual(call(), 'reply')
                    query.assert_called_once()
                    stream.close.assert_not_called()
                    if case == 'close only':
                        with self.assertRaises(PermissionError) as failed: relay.close()
                        self.assertIs(failed.exception, cleanup)
                    else: relay.close()
                else:
                    with self.assertRaises(type(primary)) as failed: call()
                    self.assertIs(failed.exception, primary)
                    query.assert_not_called()
                    label = 'unclaimed relay stream' if case == 'setup and close' else 'relay connection'
                    notes = [label+' close failed: PermissionError'] if 'close' in case else []
                    self.assertEqual(getattr(primary, '__notes__', []), notes)
                if case not in ('success','close only'): relay.close()
                stream.close.assert_called_once_with()

    def test_channel_close_keeps_frame_and_dispatch_refusals(self):
        class Stream:
            def __init__(self, raw, fail):
                self.raw, self.fail, self.closes = raw, fail, 0
            def __getattr__(self, name): return getattr(self.raw, name)
            def __enter__(self): return self
            def __exit__(self, *_): self.close()
            def close(self):
                self.closes += 1
                self.raw.close()
                if self.fail: raise PermissionError('channel close')

        for role in ('client','server','broker'):
            for case in ('success','close only','refusal','refusal and close'):
                if role == 'broker' and 'refusal' not in case: continue
                with self.subTest(role=role, case=case), supervisor.ExitStack() as mocks:
                    local, remote = socket.socketpair()
                    mocks.callback(local.close)
                    mocks.callback(remote.close)
                    stream = Stream(local, 'close' in case)
                    primary = ValueError('dispatch refused')
                    end = time.monotonic()+5
                    frame = channel.HEADER.pack(1, 2)+b'{}'
                    remote.sendall(frame[:3] if role=='client' and 'refusal' in case else frame)
                    if role=='client' and 'refusal' in case: remote.shutdown(socket.SHUT_WR)
                    if role == 'client':
                        endpoint = channel.Client(stream)
                        def operation():
                            return endpoint.query(['fixture'], 1, check=lambda:None, admit=lambda _:None, deadline=end)
                    elif role == 'server':
                        endpoint = channel.Server(stream)
                        def dispatch(_):
                            if 'refusal' in case: raise primary
                            return '{}'
                        def operation(): return endpoint.handle_one(dispatch, check=lambda:None, deadline=end)
                    else:
                        unit = 'omnigenis-ns-offline-1-2.service'
                        listener = unittest.mock.Mock(family=socket.AF_UNIX)
                        listener.getsockopt.return_value = 1
                        mocks.enter_context(patch.object(read_broker, 'scoped'))
                        mocks.enter_context(patch.object(read_broker, 'accept_one', return_value=(stream,41)))
                        mocks.enter_context(patch.object(read_broker, 'guard_alive'))
                        mocks.enter_context(patch.object(read_broker, 'dispatch', side_effect=primary))
                        pin = mocks.enter_context(patch.object(os,'close', side_effect=OSError('pin close')
                                                               if 'close' in case else None))
                        publish = mocks.enter_context(patch.object(read_broker,'publish_ledger'))
                        def operation(): return read_broker.serve(listener,unit,'fixture','a'*64)
                    if 'refusal' in case:
                        with self.assertRaises(EOFError if role == 'client' else ValueError) as caught: operation()
                        if role == 'client': self.assertEqual(str(caught.exception),'relay closed mid-frame')
                        else: self.assertIs(caught.exception,primary)
                        notes = []
                        if 'close' in case:
                            label = {'client':'relay client','server':'relay server','broker':'broker stream'}[role]
                            notes.append(label+' close failed: PermissionError')
                            if role == 'broker': notes.append('broker peer pin close failed: OSError')
                        self.assertEqual(getattr(caught.exception,'__notes__',[]),notes)
                        if role == 'broker':
                            pin.assert_called_once_with(41)
                            publish.assert_not_called()
                    else:
                        reply = operation()
                        if role == 'client': self.assertEqual(reply,'{}')
                        else: self.assertEqual(channel._recv(remote,1,2,end,lambda:None),b'{}')
                        self.assertEqual(stream.closes,0)
                        if case == 'close only':
                            with self.assertRaises(PermissionError): endpoint.close()
                        else: endpoint.close()
                    if role != 'broker' and 'refusal' in case: endpoint.close()
                    self.assertEqual(stream.closes,1)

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
        now=0.0
        resumes=iter((.02,.08,.1))
        def empty():
            nonlocal now
            now=next(resumes)
            raise socket.timeout()
        listener=types.SimpleNamespace(settimeout=slices.append,accept=empty)
        with patch.object(peer.time,'monotonic',side_effect=lambda:now):
            with self.assertRaisesRegex(ValueError,'accept deadline'):
                peer.accept_one(listener,'omnigenis-ns-offline-1-2.service',.1,alive=lambda:checks.append(1))
        self.assertEqual(len(checks),3)
        self.assertEqual(slices[:2],[.05,.05])
        self.assertAlmostEqual(slices[2],.02)

    def test_client_rechecks_liveness_and_cutoff_after_response_decode(self):
        for finished,cancelled in ((.99,False),(1.0,False),(1.01,False),(.99,True)):
            with self.subTest(finished=finished,cancelled=cancelled):
                now=0.0
                cancel=RuntimeError('observation cancelled')
                class Reply(bytes):
                    def decode(self,encoding):
                        nonlocal now
                        now=finished
                        return super().decode(encoding)
                def check():
                    if cancelled and now==finished: raise cancel
                sock,peer_sock=channel.exchange_socket()
                with sock,peer_sock, patch.object(channel,'_send'), \
                     patch.object(channel,'_recv',return_value=Reply(b'hello')), \
                     patch.object(channel.time,'monotonic',side_effect=lambda:now):
                    client=channel.Client(sock)
                    def query():
                        return client.query([],1,check=check,admit=lambda _:None,deadline=1.0)
                    if cancelled:
                        with self.assertRaises(RuntimeError) as stopped: query()
                        self.assertIs(stopped.exception,cancel)
                    elif finished>=1.0:
                        with self.assertRaisesRegex(TimeoutError,'relay deadline'): query()
                    else:
                        self.assertEqual(query(),'hello')
                    self.assertEqual(sock.fileno()==-1,cancelled or finished>=1.0)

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
