import os
import signal
import shutil
import socket
from contextlib import ExitStack
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import supervisor_readonly_recheck_candidate as s

def retire_owned_fixture(pid):
    """Test-only cleanup: opt out if the single-threaded runner no longer owns this child."""
    opts=os.WEXITED|os.WNOHANG|os.WNOWAIT
    def terminal():
        return os.waitid(os.P_PID,pid,opts)
    try:
        if terminal() is None:
            try:
                handle=os.pidfd_open(pid)
            except OSError:
                # Non-consuming targeted wait proves this unreaped direct child.
                if terminal() is None:
                    try: os.kill(pid,signal.SIGKILL)
                    except ProcessLookupError: pass
            else:
                try:
                    try: signal.pidfd_send_signal(handle,signal.SIGKILL)
                    except ProcessLookupError: pass
                finally: os.close(handle)
        end=time.monotonic()+2
        while time.monotonic()<end:
            if os.waitpid(pid,os.WNOHANG)[0]==pid: return
            time.sleep(.002)
        raise TimeoutError('owned fixture still not waitable')
    except ChildProcessError:
        pass

class Regressions(unittest.TestCase):
    def worker_executable(self,tmp):
        local=Path(__file__).resolve().with_name('owned-worker-fixture')
        if local.is_file() and os.access(local,os.X_OK):
            return local  # Optional prebuilt fixture for a host without a compiler.
        cc=shutil.which('cc')
        if cc is None:
            self.skipTest('C compiler (cc) unavailable and no prebuilt test fixture')
        out=Path(tmp)/'owned-worker-fixture'
        subprocess.run([cc,'-pthread','-Wall','-Wextra','-Werror','-o',str(out),str(local.with_suffix('.c'))],
                       check=True,timeout=10)
        return out

    def sample_at(self, active, end):
        cfg=dict(interval_ns=10, reap_ns=20, max_gap_ns=100, max_scan_ns=100, cancelled=lambda:None)
        a=s.Accounting(40,100,1000,cfg)
        a.work_active=active
        a.solo=lambda:[dict(rss_bytes=1)]
        a.check_previous=lambda _:None
        with patch.object(s,'clock',side_effect=[50,79,end, end]):
            try:
                a.sample('root')
            except ValueError as exc:
                self.assertIn('cleanup reserve',str(exc))
        return a.receipt['samples']

    def test_active_sample_boundary(self):
        self.assertEqual(len(self.sample_at(True,79)),1)
        self.assertFalse(self.sample_at(True,80))
        self.assertFalse(self.sample_at(True,81))

    def test_outside_work_uses_full_deadline(self):
        self.assertEqual(len(self.sample_at(False,81)),1)

    @unittest.skipUnless(os.geteuid()!=0,'run under the unprivileged test account')
    def test_owned_group_can_be_retired_but_not_granted(self):
        self.exercise_owned_group()

    def exercise_owned_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe=self.worker_executable(tmp)
            p=subprocess.Popen([exe],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            h=fd=None
            try:
                h=os.pidfd_open(p.pid)
                fd=os.open('/proc/'+str(p.pid),s.DIR)
                deadline=time.monotonic()+2
                while not s._stat(fd,p.pid)[0][2] and time.monotonic()<deadline:
                    time.sleep(.002)
                self.assertTrue(s._stat(fd,p.pid)[0][2])
                self.assertGreater(len(s._terminal_task_names(fd,lambda:None)),1)
                self.assertIsNone(os.waitid(os.P_PIDFD,h,s.OBSERVE))
                cfg=dict(uid=os.getuid(),gid=os.getgid(),pid_ns=s._namespace(fd,'pid'),user_ns=s._namespace(fd,'user'))
                a=SimpleNamespace(owner=os.getpid(),cfg=cfg)
                pin=s.DirectPin(p.pid,fd,h)
                with self.assertRaises((ValueError,OSError)):
                    pin.proof(a)
                self.assertTrue(hasattr(pin,'retirement_proof'),'separate retirement proof missing')
                self.assertFalse(pin.retirement_proof(a)['terminal'])
                with self.assertRaisesRegex(ValueError,'not the pinned direct child'):
                    pin.retirement_proof(SimpleNamespace(owner=0,cfg=cfg))
                signal.pidfd_send_signal(h,signal.SIGKILL)
                self.assertEqual(p.wait(timeout=2),-signal.SIGKILL)
            finally:
                try:
                    if p.returncode is None:
                        try:
                            if h is None: p.kill()
                            else: signal.pidfd_send_signal(h,signal.SIGKILL)
                        except ProcessLookupError: pass
                        p.wait(timeout=10)
                finally:
                    if fd is not None: os.close(fd)
                    if h is not None: os.close(h)

    @unittest.skipUnless(os.geteuid()!=0,'run under the unprivileged test account')
    def test_native_retirement_clears_only_after_wait(self):
        for adoptee in (False,True):
            with self.subTest(adoptee=adoptee):
                self.native_retire(adoptee)

    def native_retire(self, adoptee):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as restore:
            exe=self.worker_executable(tmp)
            lib=s._libc()
            self.assertEqual(s._flag(lib),0)
            for sig in s.CANCEL_SIGNALS:
                old=signal.signal(sig,lambda *_:None)
                restore.callback(signal.signal,sig,old)
            s._prctl(lib,36,1)
            restore.callback(s._prctl,lib,36,0)
            self.assertEqual(s._flag(lib),1)
            read,write=os.pipe()
            restore.callback(os.close,read)
            write_guard=restore.enter_context(ExitStack())
            write_guard.callback(os.close,write)
            pid=body=None
            try:
                body=os.fork()
                if body==0:
                    try:
                        os.close(read)
                        if not adoptee:
                            os.execv(exe,[str(exe)])
                        pid=os.fork()
                        if pid==0:
                            os.execv(exe,[str(exe)])
                        os.write(write,str(pid).encode())
                        os._exit(0)
                    except BaseException:
                        os._exit(127)
                write_guard.close()
                if adoptee:
                    pid=int(os.read(read,64))
                    self.assertEqual(os.waitid(os.P_PID,body,os.WEXITED|os.WNOWAIT).si_status,0)
                else:
                    pid=body
                owner=os.getpid()
                with ExitStack() as fds:
                    fd=os.open('/proc/'+str(pid),s.DIR); fds.callback(os.close,fd)
                    h=os.pidfd_open(pid); fds.callback(os.close,h)
                    root=os.open('/proc/self',os.O_RDONLY|os.O_DIRECTORY); fds.callback(os.close,root)
                    deadline=time.monotonic()+2
                    while not s._stat(fd,pid)[0][2] and time.monotonic()<deadline:
                        time.sleep(.002)
                    self.assertTrue(s._stat(fd,pid)[0][2])
                    self.assertIsNone(os.waitid(os.P_PIDFD,h,s.OBSERVE))
                    now=s.clock()
                    cfg=dict(uid=os.getuid(),gid=os.getgid(),pid_ns=s._namespace(root,'pid'),
                             user_ns=s._namespace(root,'user'),lib=lib,root_identity=s._stat(root,owner)[0],
                             grace_ns=20_000_000,reap_ns=500_000_000,interval_ns=10_000_000)
                    a=s.Accounting(now,now+1_000_000_000,1_000_000,cfg)
                    a.receipt['failure_ns']=now
                    c=s.Custody(a)
                    c.set_here=True
                    c.pid=body
                    if not adoptee:
                        c.pin=s.DirectPin(pid,fd,h)
                    wake,writer=os.pipe(); os.close(writer); fds.callback(os.close,wake)
                    sock,peer=socket.socketpair(); peer.close(); fds.callback(sock.close)
                    c.retire(sock,wake)
                    self.assertFalse(a.receipt['quarantine'])
                    r=a.receipt['retirement']
                    self.assertEqual(r['status'],'REFUSED_RETIRED')
                    self.assertTrue(r['all_eligible_echild'])
                    self.assertTrue(r['wake_eof'] and r['peer_eof'])
                    self.assertEqual(s._flag(lib),0)
                    if adoptee:
                        row,=r['adoptees']
                        self.assertEqual(row['proof']['pid'],pid)
                        wait,stop=row['wait4'],row['stop_ns']
                        self.assertEqual(a.receipt['body_wait4']['exitcode'],0)
                    else:
                        self.assertFalse(r['adoptees'])
                        wait,stop=a.receipt['body_wait4'],r['body_stop_ns']
                    self.assertEqual(wait['exitcode'],-signal.SIGKILL)
                    self.assertLessEqual(r['grace_ns'],stop)
                    self.assertLessEqual(stop,wait['returned_ns'])
                    self.assertLessEqual(wait['returned_ns'],r['cutoff_ns'])
                    self.assertTrue(s._empty_wait())
            finally:
                # Cleanup both known children before restoring the runner.
                # Collect the original first so any announced adoptee is ours.
                with ExitStack() as children:
                    if pid is not None and pid!=body: children.callback(retire_owned_fixture,pid)
                    if body not in (None,0): children.callback(retire_owned_fixture,body)

if __name__=='__main__':
    unittest.main(verbosity=2)
