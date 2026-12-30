import copy
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import validate_representatives as validator
from validate_representatives import assess, require_validation, canonical_config
import json
from boundary_candidates import propose

REFERENCE={'index':515,'work':[60,40],'raw_work':[65,45],
           'bbv':{'hart0:0x100':60,'hart1:0x200':40}}
POLICY={'minimum_replays':2,'max_effective_work_relative_error':0.02,
        'max_normalized_bbv_l1_distance':0.05}
def good():
    return {'returncode':0,'normal_exit':True,'good_trap':True,
            'observation':{'start_hits':1,'end_hits':1,'order_error':False,
            'counts_valid':True,'user_privilege_available':[True,True],
            'unmapped_instructions':0,'work':[60,40],'raw_work':[65,45],
            'bbv':dict(REFERENCE['bbv']),'raw_bbv':{'hart0:0x100':65,'hart1:0x200':45}}}

class ReplayTests(unittest.TestCase):
    def test_repeated_normal_ordered_matching_work_passes_screen(self):
        self.assertEqual(assess([good(),good()],REFERENCE,POLICY)['screening_status'],'PASS')
    def test_normal_exit_does_not_mask_end_before_start(self):
        x=good();x['observation']['order_error']=True
        a=assess([x,good()],REFERENCE,POLICY)
        self.assertEqual(a['endpoint_order'],'FAIL');self.assertEqual(a['normal_exit'],'PASS')
        self.assertEqual(a['screening_status'],'FAIL')
    def test_work_change_and_thread_feature_change_fail_separately(self):
        x=good();x['observation'].update(work=[120,80],bbv={'hart0:0x100':120,'hart1:0x200':80},raw_work=[130,90],raw_bbv={'hart0:0x100':130,'hart1:0x200':90})
        result=assess([x,good()],REFERENCE,POLICY)
        self.assertEqual(result['work_screen'],'FAIL')
        self.assertEqual(result['screening_status'],'PASS')
        self.assertEqual(result['work_action'],'WARN_ONLY')
        x=good();x['observation']['bbv']={'hart0:0x300':60,'hart1:0x400':40}
        result=assess([x,good()],REFERENCE,POLICY)
        self.assertEqual(result['work_screen'],'FAIL')
        self.assertEqual(result['screening_status'],'PASS')
        self.assertEqual(result['work_action'],'WARN_ONLY')
    def test_one_replay_and_missing_privilege_cannot_pass(self):
        self.assertNotEqual(assess([good()],REFERENCE,POLICY)['screening_status'],'PASS')
        x=good();x['observation']['user_privilege_available']=[True,False]
        self.assertNotEqual(assess([x,good()],REFERENCE,POLICY)['screening_status'],'PASS')
    def test_unmapped_missing_endpoint_and_corrupt_bbv_fail(self):
        for field,value in [('end_hits',0),('counts_valid',False)]:
            x=good();x['observation'][field]=value
            self.assertNotEqual(assess([x,good()],REFERENCE,POLICY)['screening_status'],'PASS')
    def test_missing_work_metrics_are_warning_not_abort(self):
        x=good();x['observation']['bbv']={}
        result=assess([x,good()],REFERENCE,POLICY)
        self.assertEqual(result['screening_status'],'PASS')
        self.assertEqual(result['work_screen'],'FAIL')

    def test_policy_cannot_disable_replays_or_use_nan_threshold(self):
        for change in [{'minimum_replays':0},{'max_effective_work_relative_error':float('nan')}]:
            with self.assertRaises(ValueError):assess([good(),good()],REFERENCE,{**POLICY,**change})
    def test_no_validation_blocks_emu_without_running_anything(self):
        with tempfile.TemporaryDirectory() as t:
            with self.assertRaisesRegex(ValueError,'validation'):
                require_validation(Path(t),'demo',{'representative':'1'},Path('/tmp/restorer'))
    def test_config_output_path_does_not_change_semantic_identity(self):
        x={'region':1,'start_pc':'0x100','start_count':'12','output':'/a'}
        self.assertEqual(canonical_config(x),canonical_config({**x,'output':'/b','start_count':12}))

class CandidateTests(unittest.TestCase):
    def test_merge_to_same_header_and_keep_counts_vectors(self):
        def marker(pc,n):return {'pc':pc,'count':str(n),'kind':'pc','hart':0}
        regions=[{'index':515,'start':marker('0x100',10),'end':marker('0x200',3),
                  'work':[6,4],'raw_work':[7,5],'bbv':{'hart0:0x100':6,'hart1:0x200':4}},
                 {'index':516,'start':marker('0x200',3),'end':marker('0x100',20),
                  'work':[8,2],'raw_work':[9,3],'bbv':{'hart0:0x100':8,'hart1:0x200':2}}]
        x=propose(regions,515,{'0x100','0x200'},max_span=4)[0]
        self.assertEqual(x['start']['pc'],x['end']['pc'])
        self.assertEqual(x['work'],[14,6]);self.assertEqual(x['bbv']['hart0:0x100'],14)
        self.assertEqual(x['origin_regions'],[515,516])
        self.assertFalse(x['validated']);self.assertTrue(x['requires_reclustering'])
    def test_no_candidate_when_only_reverse_or_unapproved_header(self):
        regions=[{'index':0,'start':{'pc':'0x100','count':'20','kind':'pc'},
                  'end':{'pc':'0x100','count':'10','kind':'pc'},'work':[1,1],
                  'raw_work':[1,1],'bbv':{}}]
        self.assertEqual(propose(regions,0,{'0x100'},max_span=1),[])


class AdmissionEvidenceTests(unittest.TestCase):
    def test_gate_recomputes_raw_evidence_and_detects_stale_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);old=validator.PIPE;validator.PIPE=root/'pipeline'
            try:
                maps=root/'maps/demo';maps.mkdir(parents=True)
                profile=root/'profiles/demo';profile.mkdir(parents=True)
                (profile/'profile').mkdir();(root/'clusters/demo').mkdir(parents=True)
                image=validator.PIPE/'images/demo';image.mkdir(parents=True)
                def put(path,value):
                    path.write_text(json.dumps(value))
                binary=root/'binary';binary.write_text('ELF fixture')
                firmware=root/'firmware';firmware.write_text('firmware fixture')
                qemu=root/'qemu';qemu.write_text('QEMU identity fixture')
                plugin=root/'plugin';plugin.write_text('plugin identity fixture')
                restorer=root/'restorer';restorer.write_text('restorer fixture')
                cp=root/'cp.zstd';cp.write_text('checkpoint identity fixture')
                put(Path(str(cp)+'.markers.json'),{'pc_counts':{'0x100':0,'0x200':0}})
                put(maps/'map-summary.json',{'binary':str(binary),'binary_sha256':validator.sha(binary)})
                (maps/'static-blocks.tsv').write_text('0x100 0x300 100\n')
                (maps/'sync-ranges.tsv').write_text('')
                put(profile/'identity.json',{'binary_sha256':validator.sha(binary),'firmware_sha256':validator.sha(firmware),'qemu_sha256':validator.sha(qemu),'argv':['2']})
                put(image/'image.json',{'binary_sha256':validator.sha(binary),'firmware':str(firmware),'argv':['2']})
                (profile/'profile/looppoint-regions.jsonl').write_text(json.dumps({'type':'region',**REFERENCE})+'\n')
                put(root/'clusters/demo/looppoint.json',{})
                cfg={'start_pc':'0x100','start_count':'1','start_baseline':0,'start_kind':'pc',
                     'end_pc':'0x200','end_count':'1','end_baseline':0,'end_kind':'pc'}
                record={'representative':'515','checkpoint':str(cp),'region_config':cfg,'W':{},'S':{},'E':{},'multiplier':1,'cluster_weight':1}
                ident=validator.identity(root,'demo',record,qemu,plugin,restorer)
                dest=root/'representative-validation/demo/515';dest.mkdir(parents=True)
                runs=[]
                for i in range(2):
                    work=dest/str(i);work.mkdir();obs=good()['observation']
                    obs.update(start_pc=0x100,end_pc=0x200,start_target=1,end_target=1,
                               events=[{'kind':'S','count':1},{'kind':'E','count':1}])
                    put(work/'observation.json',obs);(work/'out').write_text('Hit GOOD TRAP')
                    (work/'region.cfg').write_text(''.join(f'{k} {v}\n' for k,v in cfg.items()))
                    (work/'uart').write_text('SPLASH_EXIT workload=demo wait_status=0')
                    paths={'observation':work/'observation.json','config':work/'region.cfg','stdout':work/'out','uart':work/'uart'}
                    runs.append({'returncode':0,'files':{k:{'path':str(p),'sha256':validator.sha(p)} for k,p in paths.items()}})
                report={'identity':ident,'policy':POLICY,'runs':runs,'assessment':{'screening_status':'PASS'}}
                # Gate accepts only policy at least as strict as its built-in limits.
                report['policy']=validator.DEFAULT_POLICY
                put(dest/'validation.json',report)
                self.assertEqual(require_validation(root,'demo',record,restorer)['screening_status'],'PASS')
                p=Path(runs[0]['files']['observation']['path']);obs=json.loads(p.read_text());obs['events'].reverse();put(p,obs)
                runs[0]['files']['observation']['sha256']=validator.sha(p)
                put(dest/'validation.json',report)
                with self.assertRaisesRegex(ValueError,'rejected'):
                    require_validation(root,'demo',record,restorer)
                cp.write_text('changed checkpoint')
                with self.assertRaisesRegex(ValueError,'stale'):
                    require_validation(root,'demo',record,restorer)
            finally:validator.PIPE=old

if __name__=='__main__':unittest.main()
