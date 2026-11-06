"""Full saved native snapshot pagination and explicit PID/object selection."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from perfcollectios import fps_candidates as fps, app_sync_diagnostic as sync

REAL=Path(__file__).resolve().parents[3].joinpath('docs-local/ios-wechat-preacquire-real-20261103-153850/discovery')
HERE=Path('docs-local/ios-fps-candidate-selection-20261103')


def window(pid,identifier,rate,seq):
    return {'emitter_group':[pid,'/synthetic/App','50726f6365737300',identifier,'f'*64],
        'conditional_Frames_per_second_candidate':{'approximation':rate} if rate is not None else None,
        'begin_ref':{'file':'payloads.bin','seq':seq,'sha256':'a'*64},
        'end_ref':{'file':'payloads.bin','seq':seq+1,'sha256':'b'*64}}


class CandidateTests(unittest.TestCase):
    def test_real_full_654_rows_include_tail_and_recover_WeChat_path(self):
        catalog=fps.ProcessCatalog.from_discovery(REAL)
        cursor=None;rows=[]
        while True:
            page=catalog.page(cursor=cursor,page_size=50)
            self.assertLessEqual(len(fps.packed(page)),fps.PAGE_BYTES)
            rows.extend(page['rows']);cursor=page['next_cursor']
            if cursor is None:break
        self.assertEqual(len(rows),654)
        self.assertEqual(len({r['raw_row_index'] for r in rows}),654)
        self.assertIn(715,[r['pid'] for r in rows]);self.assertIn(5050,[r['pid'] for r in rows])
        self.assertEqual(next(r['raw_row_index'] for r in rows if r['pid']==715),567)
        self.assertEqual(next(r['raw_row_index'] for r in rows if r['pid']==5050),652)
        chosen=catalog.select([935,5050])
        self.assertTrue(chosen[0]['path'].endswith('/WeChat.app/WeChat'))
        self.assertEqual(chosen[0]['path_source'],'realAppName')
        self.assertEqual(chosen[1]['relationship_to_bundle'],'unknown')
        self.assertEqual(chosen[1]['miniapp_ownership'],'unknown')
        self.assertIsNone(chosen[1]['cpu']['value']);self.assertIsNone(chosen[1]['memory']['value'])
        self.assertEqual([r['pid'] for r in catalog.page(query='5050')['rows']],[5050])
        self.assertEqual(chosen[1]['binding'],'user_selected_from_snapshot')
        HERE.mkdir(exist_ok=True)
        (HERE/'real-catalog-receipt.json').write_text(json.dumps({'device_operations':False,'source_summary_inventory_count':len(fps.read_json(REAL/'candidates.json',64*1024)['process_inventory']),
            'full_catalog_count':len(rows),'PID_order':[r['pid'] for r in rows],
            'main_page':catalog.page(page_size=5),'search_WebContent':catalog.page(query='WebContent'),
            'search_GPU':catalog.page(query='WebKit.GPU'),'explicit_selection':chosen},ensure_ascii=False,indent=2),encoding='utf-8')

    def test_path_compatibility_keeps_nonpath_real_name(self):
        rows=[{'pid':10,'name':'App','realAppName':'游戏名字'},
              {'pid':11,'name':'App2','realAppName':'relative/App'},
              {'pid':12,'name':'App3','realAppName':'/var/App3'},
              {'pid':13,'name':'App4','path':'/real/first','realAppName':'/real/second'},
              {'pid':14,'name':'App5','realAppName':'/bad\x00name'}]
        result=sync.select_candidates(rows,10,selected_pids=[11,12,13])
        self.assertIsNone(result[0]['path']);self.assertEqual(result[0]['realAppName'],'游戏名字')
        self.assertIsNone(result[1]['path']);self.assertEqual(result[2]['path'],'/var/App3')
        self.assertEqual(result[3]['path'],'/real/first');self.assertEqual(result[3]['path_source'],'path')
        self.assertIsNone(fps.process_fields(rows[4])['path'])

    def test_cursor_bound_to_snapshot_and_query_and_search_casefold(self):
        cat=fps.ProcessCatalog.from_discovery(REAL)
        first=cat.page(page_size=1,query='webKit')
        self.assertIsNotNone(first['next_cursor'])
        second=cat.page(page_size=1,query='WEBKIT',cursor=first['next_cursor'])
        self.assertNotEqual(first['rows'][0]['pid'],second['rows'][0]['pid'])
        with self.assertRaises(ValueError):cat.page(query='wechat',cursor=first['next_cursor'])
        with self.assertRaises(ValueError):cat.page(cursor='0'*64+':123:1')
        with self.assertRaises(ValueError):cat.page(page_size=51)
        with self.assertRaises(ValueError):cat.page(query='a'*129)

    def test_explicit_unknown_selection_not_ranked_by_cpu(self):
        cat=fps.ProcessCatalog.from_discovery(REAL)
        self.assertEqual([r['pid'] for r in cat.select([5050])],[5050])  # No forced main PID or recommendation gate.
        with self.assertRaises(ValueError):cat.select([True])
        with self.assertRaises(ValueError):cat.select([935,935])
        with self.assertRaises(ValueError):cat.select([99999999])
        with self.assertRaises(ValueError):cat.select([1,2,3,4,5])

    def test_snapshot_SHA_range_and_unsupported_snapshot_fail_explicitly(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=fps.read_json(REAL/'candidates.json',64*1024)
            (root/'process-discovery.jsonl').write_bytes(b'{}\n')
            (root/'candidates.json').write_text(json.dumps(source),encoding='utf-8')
            with self.assertRaises(ValueError):fps.ProcessCatalog.from_discovery(root)
            source['discovery_ref']['file']='../escape'
            (root/'candidates.json').write_text(json.dumps(source),encoding='utf-8')
            with self.assertRaises(ValueError):fps.ProcessCatalog.from_discovery(root)
            with self.assertRaises(ValueError):fps.decode_snapshot({'$type':'unsupported','python_type':'NSArray'})

    def test_duplicate_or_invalid_pid_is_visible_but_not_selectable(self):
        cat=fps.ProcessCatalog([{'pid':10,'name':'one'},{'pid':10,'name':'two'},{'pid':0,'name':'kernel'}],10,{'file':'fake','sha256':'a'*64})
        self.assertEqual(len(cat.page()['rows']),3)
        self.assertTrue(all(not r['selectable'] for r in cat.page()['rows']))
        with self.assertRaises(ValueError):cat.select([10])

    def test_same_PID_multiple_objects_keep_separate_rates_and_explicit_choice(self):
        replays=[{'pid':935,'windows':[window(935,'11'*9,60.,1),window(935,'22'*9,30.,3)],'metadata':[],
                  'source_hashes':{'payloads.bin':'a'*64}}]
        cat=fps.EmitterCatalog(replays);rows=cat.page()['rows']
        self.assertEqual(len(rows),2);self.assertEqual({tuple(r['rates']) for r in rows},{(60.,),(30.,)})
        chosen=cat.select([rows[1]['object_id']]);self.assertEqual(len(chosen),1)
        self.assertEqual(chosen[0]['relationship_to_miniapp'],'unknown')
        self.assertEqual(len(cat.windows_for([rows[1]['object_id']])[0]['windows']),1)
        changed=copy.deepcopy(replays);changed[0]['source_hashes']['payloads.bin']='b'*64
        with self.assertRaises(ValueError):fps.EmitterCatalog(changed).select([rows[1]['object_id']])

    def test_missing_windows_or_rate_never_zero_or_hide_other_PID(self):
        cat=fps.EmitterCatalog([{'pid':935,'windows':[]},{'pid':5050,'windows':[window(5050,'33'*9,None,1)]}])
        rows=cat.page()['rows'];self.assertEqual(len(rows),1);self.assertEqual(rows[0]['pid'],5050)
        self.assertFalse(rows[0]['rates_available']);self.assertEqual(rows[0]['rates'],[])
        self.assertIsNone(rows[0]['memory']['value'])

    def test_wrong_emitter_PID_not_relabelled(self):
        with self.assertRaises(ValueError):fps.EmitterCatalog([{'pid':935,'windows':[window(5050,'33'*9,20.,1)]}])

    def test_replay_selected_delegates_existing_C_and_does_not_open_provider(self):
        cat=fps.ProcessCatalog.from_discovery(REAL);selection=cat.select([935,5050])
        with patch.object(sync,'replay_candidates',return_value=['checked']) as replay:
            self.assertEqual(fps.replay_selected('recorded-source',selection),['checked'])
            replay.assert_called_once_with('recorded-source',selection)


if __name__=='__main__':unittest.main()
