from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lp_pipeline.validation.probe import prepare_request,validate_capture

H='a'*64

class DynamicLoopProbe(unittest.TestCase):
    def request(self):
        return {'schema_version':1,'binary_sha256':H,'mode':'READ_ONLY_DYNAMIC_REVIEW','map_generation_allowed':False,
            'loops':[{'probe_id':1,'loop_id':'q','header':'0x100','instruction_pcs':['0x100','0x104'],'decision':'KEEP'}]}

    def test_request_is_bound_to_elf_instructions_and_never_admits_filter(self):
        request=self.request();scfg={'binary_sha256':H,'nodes':[{'id':'0x100','instruction_pcs':['0x100','0x104']}]}
        self.assertEqual(prepare_request(request,scfg),'0x100\t1\n0x104\t1\n')
        request['loops'][0]['decision']='FILTER'
        with self.assertRaisesRegex(ValueError,'KEEP'):prepare_request(request,scfg)
        request=self.request();request['loops'][0]['instruction_pcs'].append('0x108')
        with self.assertRaisesRegex(ValueError,'instruction'):prepare_request(request,scfg)

    def test_complete_probe_records_address_changes_and_peer_publication(self):
        request=self.request();events=[
            {'event':'PROBE_ENTER','seq':1,'thread_id':'t','probe_id':1,'episode':1,'pc':'0x100'},
            {'event':'PROBE_READ','seq':2,'thread_id':'t','probe_id':1,'episode':1,'pc':'0x100','address':'0x900','value':'0x0','size':4},
            {'event':'PROBE_READ','seq':3,'thread_id':'t','probe_id':1,'episode':1,'pc':'0x100','address':'0x904','value':'0x0','size':4},
            {'event':'PROBE_WRITE','seq':4,'thread_id':'p','pc':'0x200','address':'0x904','value':'0x1','size':4},
            {'event':'PROBE_READ','seq':5,'thread_id':'t','probe_id':1,'episode':1,'pc':'0x100','address':'0x904','value':'0x1','size':4,'writer_seq':4,'writer_thread_id':'p','writer_pc':'0x200'},
            {'event':'PROBE_EXIT','seq':6,'thread_id':'t','probe_id':1,'episode':1,'pc':'0x108'},
            {'event':'COMPLETE','roi_end_seen':True,'missing_registers':0,'probe_dropped_events':0,'open_probe_episodes':0}]
        result=validate_capture(events,request)
        loop=result['loops'][0]
        self.assertEqual(loop['distinct_read_addresses'],2)
        self.assertEqual(loop['peer_publication_reads'],1)
        self.assertEqual(loop['episodes'],1)
        self.assertFalse(result['map_generation_allowed'])
        self.assertEqual(loop['decision'],'KEEP')
        events[-1]['probe_dropped_events']=1
        with self.assertRaisesRegex(ValueError,'incomplete'):validate_capture(events,request)

    def test_missing_exit_or_write_does_not_become_semantic_proof(self):
        e=[{'event':'PROBE_ENTER','seq':1,'thread_id':'t','probe_id':1,'episode':1,'pc':'0x100'},
           {'event':'COMPLETE','roi_end_seen':True,'missing_registers':0,'probe_dropped_events':0,'open_probe_episodes':0}]
        with self.assertRaisesRegex(ValueError,'open'):validate_capture(e,self.request())

if __name__=='__main__':unittest.main()
