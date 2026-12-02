from contextlib import ExitStack
from types import SimpleNamespace as NS
from unittest import TestCase, main
from unittest.mock import patch
import supervisor_readonly_recheck_candidate as reader

class PeriodicReached(ValueError):
    pass

class MonitorCases:
    def exercise(self, *, fresh, done=True, exitcode=0, expired=False, outstanding=False):
        s=self.module
        event=NS(now=1)
        def check():
            if event.now>=1000: raise ValueError('deadline check')
            return event.now
        sock,wake,handle=11,12,13
        child=NS(pid=42,handle=handle,launch_state='awaiting hello',wake_eof=False,
                 launch_witness=lambda:{'ino':100},streams=lambda *_args,**_kwargs:None)
        a=NS(cfg=dict(tick=100,interval_ns=100,max_gap_ns=500,reap_ns=50,max_scan_ns=100,
                      split_write=None,nice=0,memory=NS(close=lambda:None)),deadline=1000,
             next_tick=100,last_start=0,work_active=True,owner=1,limit=999,
             receipt={},check=check)
        sends=[]; reaps=[]; samples=[]; self.observed=NS(reaps=reaps,samples=samples,sends=sends)
        packets=iter([('hello',1,None),('started',1,109),('done',2,{'ok':True})])
        schedule=[(10,[sock]),(100,[]),(110,[sock])]
        if done: schedule.append((120,[sock]))
        schedule.extend([(210,[]),(1000 if expired else 211,[dict(terminal=handle,cancel=wake)[k] for k in fresh])])
        selects=iter(schedule)
        def selectable(channels, _w, _x, timeout):
            t,result=next(selects)
            event.now=t
            if t>210: self.assertEqual(timeout,0)
            self.assertTrue(set(result)<=set(channels))
            return result,[],[]
        def sample(label, _pid, **_):
            samples.append(label)
            a.last_start=event.now
            if label=='busy-admission':
                a.next_tick=200
                a.receipt['headroom_attempt'].update(first_units=1,last_units=4,scan_end_ns=104)
                return dict(member_count=2,start_ns=100,end_ns=104,sequence=2,scan_cpu_ns=3)
            if label=='body-handoff':
                a.next_tick=210
            if label=='periodic':
                raise PeriodicReached('periodic sample still required')
            return dict(sequence=1,end_ns=event.now)
        def reap(_deadline):
            reaps.append(1)
            a.receipt['body_wait4']={'exitcode':exitcode,'ru_maxrss_bytes':1}
            return True
        a.sample=sample; child.reap=reap
        with ExitStack() as stack:
            def put(obj,key,value):
                stack.enter_context(patch.object(obj,key,value))
            put(s,'clock',lambda:event.now)
            put(s.select,'select',selectable)
            put(s.os,'read',lambda *_:b'x')
            put(s.signal,'pidfd_send_signal',lambda *_:None)
            put(s,'_receive',lambda _sock:next(packets))
            put(s,'_send',lambda _sock,msg:sends.append(msg))
            put(s,'_scheduler',lambda *_:None)
            put(s,'_live_gate',lambda *_:event.now)
            put(s,'_reserve',lambda *_:None)
            put(s,'_root_view',lambda *_:[99] if outstanding else [])
            put(s,'_empty_wait',lambda:True)
            return s._monitor(a,child,sock,wake)

    def test_stale_empty_readiness_does_not_start_census_on_proved_retirement(self):
        self.assertEqual(self.exercise(fresh=['terminal']),{'ok':True})
        self.assertEqual(self.observed.samples,['body-start','busy-admission','body-handoff'])
        self.assertEqual(len(self.observed.reaps),1)

    def test_still_running_is_not_admitted(self):
        with self.assertRaises(PeriodicReached):
            self.exercise(fresh=[])
        self.assertFalse(self.observed.reaps)

    def test_cancellation_seen_on_refresh_vetoes_retirement(self):
        with self.assertRaisesRegex(ValueError,'body cancellation signal'):
            self.exercise(fresh=['cancel','terminal'])
        self.assertFalse(self.observed.reaps)

    def test_bad_exit_after_refresh_still_fails(self):
        with self.assertRaisesRegex(ValueError,'incomplete or failed body exit'):
            self.exercise(fresh=['terminal'],exitcode=1)
        self.assertEqual(len(self.observed.reaps),1)

    def test_before_handoff_still_samples_at_due_tick(self):
        with self.assertRaises(PeriodicReached):
            self.exercise(fresh=['terminal'],done=False)
        self.assertFalse(self.observed.reaps)

    def test_turn_deadline_is_rechecked_after_refresh(self):
        with self.assertRaisesRegex(ValueError,'deadline check'):
            self.exercise(fresh=['terminal'],expired=True)
        self.assertFalse(self.observed.reaps)

    def test_outstanding_child_still_vetoes_retirement(self):
        with self.assertRaisesRegex(ValueError,'outstanding direct child'):
            self.exercise(fresh=['terminal'],outstanding=True)
        self.assertEqual(len(self.observed.reaps),1)

class ReaderMonitor(MonitorCases,TestCase):
    module=reader

if __name__=='__main__':
    main()
