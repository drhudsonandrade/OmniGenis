import os
import tempfile
import unittest
from pathlib import Path
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import patch
import supervisor_readonly_recheck_candidate as s

class ReviewRegressions(unittest.TestCase):
    def test_terminal_enumeration_stops_at_bound(self):
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp)/'task').mkdir()
            fd=os.open(temp,s.DIR)
            seen=[]
            def fake_entries():
                for i in range(1,5000):
                    seen.append(i)
                    yield NS(name=str(i))
            try:
                with patch.object(s.os,'scandir',lambda _:nullcontext(fake_entries())):
                    with self.assertRaisesRegex(ValueError,'thread enumeration cap'):
                        s._terminal_task_names(fd,lambda:None)
                self.assertEqual(len(seen),4097)
            finally:
                os.close(fd)

    def test_terminal_walk_preserves_shape_and_checks_time(self):
        with tempfile.TemporaryDirectory() as temp:
            task=Path(temp)/'task'
            task.mkdir()
            fd=os.open(temp,s.DIR)
            try:
                self.assertEqual(s._terminal_task_names(fd,lambda:None),[])
                (task/'123').touch()
                self.assertEqual(s._terminal_task_names(fd,lambda:None),['123'])
                (task/'124').touch()
                self.assertEqual(set(s._terminal_task_names(fd,lambda:None)),{'123','124'})
                marks=[]
                def deadline():
                    marks.append(1)
                    if len(marks)==2: raise ValueError('scan cutoff')
                seen=[]
                def scan():
                    for i in range(5):
                        seen.append(i)
                        yield NS(name=str(i+1))
                with patch.object(s.os,'scandir',return_value=nullcontext(scan())):
                    with self.assertRaisesRegex(ValueError,'scan cutoff'):
                        s._terminal_task_names(fd,deadline)
                self.assertEqual(seen,[0])
            finally:
                os.close(fd)

    def test_during_retirement_only_the_future_namespace_is_optional(self):
        inode=os.stat('.')
        cfg=dict(pid_ns=7,user_ns=8,uid=9,gid=10)
        a=NS(owner=22,cfg=cfg)
        pin=object.__new__(s.DirectPin)
        pin.pid,pin.proc,pin.handle,pin.proc_id,pin.handle_id,pin.birth=41,7,8,(1,2,3),(1,2,3),100
        fields=dict(Tgid=b'41',NSpid=b'41',TracerPid=b'0',Uid=b'9 9 9 9',Gid=b'10 10 10 10',
                    CapInh=b'0',CapPrm=b'0',CapEff=b'0',CapAmb=b'0')
        fields={k.encode():v for k,v in fields.items()}
        def namespace(_fd,name):
            if name=='pid_for_children': raise FileNotFoundError('leader exited')
            return 7 if name=='pid' else 8
        with patch.object(s,'_fd_identity',return_value=(1,2,3)),patch.object(s.os,'fstat',return_value=inode), \
             patch.object(s.os,'stat',return_value=inode),patch.object(s,'_pidfd_name'), \
             patch.object(s,'_stat',side_effect=[((22,100,False),0),((22,100,False),0),
                 ((22,100,False),0),((22,100,False),0)]), \
             patch.object(s.os,'waitid',return_value=None),patch.object(s,'_status',return_value=fields), \
             patch.object(s,'_namespace',side_effect=namespace):
            with self.assertRaisesRegex(FileNotFoundError,'leader exited'):
                pin.proof(a)
            self.assertFalse(pin.retirement_proof(a)['terminal'])
            a.cfg=dict(cfg,pid_ns=6)
            with self.assertRaisesRegex(ValueError,'task namespace differs'):
                pin.retirement_proof(a)

    def test_pinned_absence_raises_transition_and_forces_fresh_pass(self):
        a=s.Accounting(0,10**15,4096,dict(interval_ns=100))
        a.active_scan={'attempts':[]}
        seen=[]
        proof={'pid':41,'numeric_path_absent':True}
        def passes(measurement,obs,closing):
            seen.append(obs)
            measurement.obs=obs
            if len(seen)==1:
                obs['terminal_group_recheck']={'result':'original_pinned_absence'}
                measurement.changed(41,proof,'pinned leaf departed in bounded group-exit recheck')
            obs['members'].append(dict(pid=22))
            return {}
        with patch.object(s.Measurement,'run',passes):
            self.assertEqual(a.combined(22,lambda:None,False,scheduled_periodic=True),[dict(pid=22)])
        self.assertEqual(len(seen),2)
        self.assertEqual(seen[0]['transition'],proof)
        self.assertFalse(seen[0]['complete'])
        self.assertEqual(a.receipt['preliminary_restarts'],1)

if __name__=='__main__':
    unittest.main(verbosity=2)
