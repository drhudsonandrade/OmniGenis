import errno
import unittest
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import Mock,call,patch
import supervisor_readonly_recheck_candidate as s
import test_local_supervisor_fixes as native

class Review4(unittest.TestCase):
    def test_flat_checks_each_entry_and_before_sort(self):
        for cutoff,entries,want in ((3,range(100),[0,1,2]),(2,range(1),[0])):
            with self.subTest(cutoff=cutoff):
                seen=[];checks=[]
                def scan():
                    for i in entries:
                        seen.append(i)
                        yield NS(name=str(i+1))
                def limit():
                    checks.append(1)
                    if len(checks)==cutoff: raise ValueError('scan cutoff')
                m=NS(check=limit,obs={},departed=set(),open_info=Mock(side_effect=AssertionError('inspected PID')))
                with patch.object(s.os,'scandir',return_value=nullcontext(scan())):
                    with self.assertRaisesRegex(ValueError,'scan cutoff'):
                        s.Measurement.flat(m,{})
                self.assertEqual(seen,want)
                m.open_info.assert_not_called()

    def test_owned_cleanup_fallback_revalidates_and_reaps(self):
        with patch.object(native.os,'waitid',side_effect=[None,None]) as waitid, \
             patch.object(native.os,'pidfd_open',side_effect=PermissionError(errno.EPERM,'test')), \
             patch.object(native.os,'kill') as kill, \
             patch.object(native.os,'waitpid',return_value=(41,9)) as consume:
            native.retire_owned_fixture(41)
        self.assertEqual(waitid.call_count,2)
        kill.assert_called_once_with(41,native.signal.SIGKILL)
        consume.assert_called_once_with(41,native.os.WNOHANG)

    def test_fallback_never_signals_if_child_ownership_lost(self):
        with patch.object(native.os,'waitid',side_effect=[None,ChildProcessError()]), \
             patch.object(native.os,'pidfd_open',side_effect=OSError()), \
             patch.object(native.os,'kill') as kill, \
             patch.object(native.os,'waitpid') as wait:
            native.retire_owned_fixture(41)
        kill.assert_not_called()
        wait.assert_not_called()

    def test_restore_even_when_child_cleanup_raises(self):
        b=native.Regressions()
        with patch.object(native.tempfile,'TemporaryDirectory',return_value=nullcontext('/unused')), \
             patch.object(b,'worker_executable',return_value='/unused-fixture'), \
             patch.object(s,'_libc',return_value='test-lib'),patch.object(s,'_flag',side_effect=[0,1]), \
             patch.object(s,'_prctl') as prctl, \
             patch.object(native.signal,'signal',return_value='previous-handler') as set_signal, \
             patch.object(native.os,'pipe',return_value=(5,6)),patch.object(native.os,'fork',return_value=41), \
             patch.object(native.os,'open',return_value=7),patch.object(native.os,'close') as close, \
             patch.object(native.os,'pidfd_open',side_effect=OSError('pidfd refused')), \
             patch.object(native,'retire_owned_fixture',side_effect=TimeoutError('cleanup timed out')):
            with self.assertRaisesRegex(TimeoutError,'cleanup timed out'):
                b.native_retire(False)
        self.assertEqual(prctl.call_args_list,[call('test-lib',36,1),call('test-lib',36,0)])
        for sig in s.CANCEL_SIGNALS:
            self.assertIn(call(sig,'previous-handler'),set_signal.call_args_list)
        self.assertCountEqual(close.call_args_list,[call(5),call(6),call(7)])

if __name__=='__main__': unittest.main(verbosity=2)
