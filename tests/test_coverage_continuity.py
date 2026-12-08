import unittest
from datetime import datetime,timedelta,timezone
from ictlab.prospective_rules import signals,GRID_RULES,RULES,LONG_RULES
class Continuity(unittest.TestCase):
    def test_registered_grid_all_h4_relations_and_thresholds(self):
        now=datetime(2026,12,1,12,tzinfo=timezone.utc)
        rows={now-timedelta(hours=30-i):{"open":100,"high":101,"low":99,"close":100,"volume":1} for i in range(30)}
        result,_=signals(rows,now,extended=True)
        self.assertEqual(set(result),set(GRID_RULES+RULES+tuple(LONG_RULES)))
        self.assertEqual(len(GRID_RULES),54)
        self.assertEqual(len(LONG_RULES),4)
        for name,(base,_) in LONG_RULES.items():self.assertEqual(result[name],result[base])
