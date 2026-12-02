import copy
import errno
import unittest
from contextlib import ExitStack, nullcontext
from unittest.mock import Mock, patch
import supervisor_readonly_recheck_candidate as s
import test_local_supervisor_fixes as native
from test_reader_recheck_receipt import check,kw,r,interrupted,departure,body,owner

class Review3(unittest.TestCase):
    def test_proc_walk_gone_needs_original_absence(self):
        for absent in (True,False):
            with self.subTest(absent=absent), ExitStack() as stack:
                a=s.Accounting(0,1000,100000,dict(interval_ns=10))
                a.previous={41:(7,(22,40,False))}
                m=s.Measurement(a,22,lambda:None,stack)
                m.obs=dict(members=[],partial_rss_bytes=0)
                verified=Mock(return_value=departure) if absent else Mock(side_effect=ValueError('pinned PID still present'))
                with patch.object(s,'_stat',return_value=((22,40,True),0)), \
                     patch.object(s,'_terminal_task_names',side_effect=FileNotFoundError(errno.ENOENT,'task vanished')), \
                     patch.object(m,'departure',verified):
                    with self.assertRaises(s.LeafTransition if absent else ValueError):
                        m.read_rows({41:(22,40,True)})
                verified.assert_called_once_with(41)
                self.assertEqual(m.obs['terminal_task_walk_gone'],'FileNotFoundError')
                if absent:self.assertEqual(m.obs['transition'],departure)
                else:self.assertNotIn('transition',m.obs)

    def test_clean_fixture_cleanup_on_setup_errors(self):
        case=native.Regressions()
        for opened in (True,False):
            with self.subTest(opened=opened):
                child=Mock(pid=41,returncode=None)
                with patch.object(native.tempfile,'TemporaryDirectory',return_value=nullcontext('/unused')), \
                     patch.object(case,'worker_executable',return_value='/unused-fixture'), \
                     patch.object(native.subprocess,'Popen',return_value=child), \
                     patch.object(native.os,'pidfd_open',side_effect=None if opened else OSError('pidfd unavailable'),
                                  return_value=7), \
                     patch.object(native.os,'open',side_effect=OSError('proc unavailable')), \
                     patch.object(native.os,'close') as close, \
                     patch.object(native.signal,'pidfd_send_signal') as stop:
                    with self.assertRaises(OSError):
                        case.test_owned_group_can_be_retired_but_not_granted()
                    child.wait.assert_called_once_with(timeout=10)
                    if opened:
                        close.assert_called_once_with(7)
                        stop.assert_called_once_with(7,native.signal.SIGKILL)
                        child.kill.assert_not_called()
                    else:
                        child.kill.assert_called_once_with()
                        stop.assert_not_called()
                        close.assert_not_called()

    def test_rebuild_publisher_output_is_replayed(self):
        settings=dict(kw['cfg'],cancelled=lambda:None,readonly_collector_group_recheck=True)
        a=s.Accounting(kw['entry_ns'],kw['deadline_ns'],kw['rss_limit'],settings)
        a.owner=10
        a.work_active=True
        a.last_start=r['samples'][0]['start_ns']
        a.next_tick=210000000
        a.receipt.update(readonly_collector_group_recheck=True,terminal_group_recheck_enabled=True,
            terminal_group_recheck_debits=1,body_wait4=r['body_wait4'],
            samples=[copy.deepcopy(r['samples'][0])],fork_begin_ns=100000000)
        moments=[210000000]
        passes=[]
        def phase(m,obs,closing):
            passes.append(obs)
            m.obs=obs
            if len(passes)==1:
                now=copy.deepcopy(interrupted)
                now.pop('end_ns');now.pop('error');now.pop('transition')
                obs.update(now)
                moments[0]=213100000
                m.changed(41,departure,'pinned leaf departed in bounded group-exit recheck')
            obs.update(members=[owner,body],prior_departures=[departure])
            moments[0]=219000000
            return {}
        with patch.object(s,'clock',lambda:moments[0]),patch.object(s.os,'getpid',lambda:10), \
             patch.object(s.Measurement,'run',phase):
            result=a.sample('periodic',child=22,_periodic_capability=s._PERIODIC_REMEASUREMENT_CAPABILITY)
        self.assertEqual(len(passes),2)
        self.assertEqual(result['terminal_group_replacement']['start_ns'],213100000)
        self.assertEqual(result['terminal_group_replacement']['end_ns'],219000000)
        self.assertEqual(check(a.receipt,**kw)['count'],1)

if __name__=='__main__': unittest.main(verbosity=2)
