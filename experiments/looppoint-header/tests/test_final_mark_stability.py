import sys,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lp_pipeline.maps.stability import audit_final_mark_profiles
class FinalMarkStability(unittest.TestCase):
    def test_requires_three_complete_profiles_with_the_frozen_final_filter(self):
        marks={'binary_sha256':'a'*64,'candidates':[]};filters={'binary_sha256':'a'*64}
        good=[{'run_id':str(i),'complete':True,'active_filter_map_sha256':'b'*64,'binary_sha256':'a'*64} for i in range(3)]
        with patch('lp_pipeline.maps.stability.audit_dynamic_maps',return_value={'mark_audit':[]}) as audit:
            self.assertEqual(audit_final_mark_profiles(filters,marks,good,'b'*64),{'mark_audit':[]})
            audit.assert_called_once()
        for profiles in [good[:2],[*good[:2],{**good[2],'active_filter_map_sha256':'c'*64}],[*good[:2],{**good[2],'complete':False}]]:
            with self.assertRaises(ValueError):audit_final_mark_profiles(filters,marks,profiles,'b'*64)
