from types import SimpleNamespace as NS
from unittest import TestCase,main
from unittest.mock import Mock,patch
import supervisor_readonly_recheck_candidate as s

class LiveRSS(TestCase):
    def test_live_zero_untrusted_before_receipt_row(self):
        info=(22,100,False)
        measurement=NS(check=Mock(),obs={'members':[],'partial_rss_bytes':0},known={41:(7,info)},
                       a=NS(limit=999999),identity=Mock(),exit_transition=Mock(return_value=None))
        with patch.object(s,'_stat',return_value=(info,0)):
            with self.assertRaisesRegex(ValueError,'unverified RSS for live member'):
                s.Measurement.read_rows(measurement,{41:info})
        self.assertEqual(measurement.obs['members'],[])
        measurement.identity.assert_not_called()
        with patch.object(s,'_stat',return_value=(info,1)):
            s.Measurement.read_rows(measurement,{41:info})
        self.assertGreater(measurement.obs['partial_rss_bytes'],0)

if __name__=='__main__': main()
