"""Native VM protocol, quotas, real byte/semantic equivalence; never connects a device."""
from private_replay_refs import private_reference
from dataclasses import replace
import hashlib,json,random,struct,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from perfcollectios import native_activity_decoder as n

PUBLIC=Path(__file__).resolve().parents[3].joinpath('docs-local')
BASE=Path('docs-local/ios-frame-presented-stats-20261102')
CASES=[('A','ios-activity-progress-retest-real-20261030',3040,BASE/'real-final'),
 ('B60',private_reference('capture_case_3'),4085,PUBLIC/private_reference('capture_case_4')),
 ('B30',private_reference('capture_case_5'),4085,PUBLIC/private_reference('capture_case_6')),
 ('B90',private_reference('capture_case_7'),4085,BASE/'high-rate-fix-20261103/real-90'),
 ('Home',private_reference('capture_case_13'),4159,BASE/'native-value-fix-20261103/real-home')]

def op(code,low=0):return struct.pack('<H',(code<<8)|low)
def push(raw):
 words=max(1,(len(raw)*8+13)//14);bits=14*words;size=bits//8+1
 decoded=raw+b'\0'*(size-len(raw));value=int.from_bytes(decoded,'big')>>(size*8-bits)
 encoded=b''.join(struct.pack('<H',((value>>(14*i))&0x3fff)|(0xc000 if i==0 else 0x8000)) for i in reversed(range(words)))
 return encoded,decoded
def table():
 return b''.join(push(x)[0] for x in (b'x',b'y',b'test\0',b'value\0'))+op(0x69,1)+op(1)

class NativeTests(unittest.TestCase):
 def test_abi_default_capacity_and_illegal_profiles(self):
  with n.Decoder(selection=0) as d:self.assertEqual(d.lib.ad_abi_version(),1)
  c=n.Capacity();self.assertEqual(c.value_bytes,c.source_bytes);self.assertEqual(c.live_bytes,4*c.source_bytes)
  for values in ({'value_bytes':True},{'depth':65},{'tables':257},{'value_bytes':1025,'message_bytes':1024,'source_bytes':1024},
                 {'source_bytes':16*1024**2+1},{'nodes':0},{'live_bytes':129*1024**2}):
   with self.assertRaises(ValueError):n.Capacity(**values)

 def test_push_bytes_padding_at_every_word_and_bit_boundary(self):
  rng=random.Random(117)
  with n.Decoder(selection=0) as d:
   d.feed(table())
   for size in range(1,260):
    raw=rng.randbytes(size);encoded,expected=push(raw)
    d.feed(encoded+op(2));self.assertEqual(d.rows[-1]['values'],[expected])
   d.finish();self.assertEqual(d.metrics()['selected_rows'],259)

 def test_every_single_split_and_random_multisplits(self):
  payload=table()+push(b'abcdef0123456789')[0]+op(0x65)+op(0x69,2)+op(2)
  with n.Decoder(selection=0) as reference:reference.feed(payload);expected=reference.rows[0]['values']
  for split in range(1,len(payload)):
   with n.Decoder(selection=0) as d:
    d.feed(payload[:split],1);d.feed(payload[split:],2);d.finish();self.assertEqual(d.rows[0]['values'],expected)
  with n.Decoder(selection=0) as d:
   for seq,byte in enumerate(payload,1):d.feed(bytes([byte]),seq)
   d.finish();self.assertEqual(d.rows[0]['values'],expected)

 def test_struct_copy_long_copy_sentinel_placeholder_debug_and_reset(self):
  p,expected=push(b'abc')
  with n.Decoder(selection=0) as d:
   d.feed(table()+p+push(b'\x01')[0]+op(0x65,255)+op(0x69,2)+op(2))
   self.assertEqual(d.rows[0]['values'],[[expected,expected]])
   d.feed(p+op(0x65)+op(0x6a,1)+op(2));self.assertEqual(d.rows[-1]['values'],[expected])
   d.feed(push(b'\0')[0]+op(0x6b)+op(0x68)+op(2));self.assertEqual(d.rows[-1]['values'],[None])
   d.feed(p+op(0x64)+p+op(2));self.assertEqual(d.rows[-1]['values'],[expected])
   d.feed(op(5));d.finish()

 def test_truncation_corruption_cancel_and_reset(self):
  bad=[(b'\x00',13),(op(0x70),4),(op(2),6),(op(0x65),5),(op(0x69,1),5),
       (op(0x6a,1),5),(op(0x6b),14),(b'\x00\x80\x00\x00',4)]
  with n.Decoder(selection=0) as d:
   for payload,code in bad:
    d.reset()
    with self.assertRaises(n.NativeError) as caught:d.feed(payload);d.finish()
    self.assertEqual(caught.exception.evidence['error_code'],code)
   d.reset();d.cancel()
   with self.assertRaises(n.NativeError) as caught:d.feed(b'\0\xc0')
   self.assertEqual(caught.exception.code,'cancelled');d.reset();d.feed(b'\0\xc0');d.finish()

 def test_value_stack_depth_node_edge_and_selection_quotas(self):
  cap=n.Capacity(value_bytes=128)
  with n.Decoder(selection=0,capacity=cap) as d:
   for words in (72,73):d.feed(b'\0\x80'*(words-1)+b'\0\xc0')
   with self.assertRaises(n.NativeError) as caught:d.feed(b'\0\x80'*73+b'\0\xc0')
   self.assertEqual(caught.exception.evidence['error_actual'],130);self.assertEqual(caught.exception.evidence['error_limit'],128)
  variants=[({'stack_nodes':1},op(0x68)*2,'stack'),({'nodes':1},push(b'a')[0]*2,'nodes'),
   ({'depth':2},push(b'a')[0]+op(0x69,1)*2,'depth'),
   ({'edges':1},push(b'a')[0]+op(0x65)+op(0x69,2),'edges')]
  for change,payload,code in variants:
   with n.Decoder(selection=0,capacity=n.Capacity(**change)) as d:
    with self.assertRaises(n.NativeError) as caught:d.feed(payload)
    self.assertEqual(caught.exception.code,code)
  with n.Decoder(selection=0,capacity=n.Capacity(selected_rows=1)) as d:
   with self.assertRaises(n.NativeError):d.feed(table()+op(0x68)+op(2)+op(0x68)+op(2))
   self.assertEqual(len(d.rows),1);self.assertEqual(d.rows[0]['values'],[None])

 def test_live_memory_input_limit_and_repeated_ownership_recovery(self):
  small=n.Capacity(stack_nodes=8,tables=1)
  with n.Decoder(selection=0,capacity=small) as d:base=d.metrics()['live_bytes']
  with n.Decoder(selection=0,capacity=replace(small,live_bytes=base+32)) as d:
   with self.assertRaises(n.NativeError) as caught:d.feed(b'\0\xc0')
   self.assertEqual(caught.exception.code,'native_memory')
  with n.Decoder(selection=0,capacity=n.Capacity(source_bytes=4,message_bytes=4,value_bytes=4)) as d:
   d.feed(b'\0\xc0'*2)
   with self.assertRaises(n.NativeError):d.feed(b'\0\xc0')
  with n.Decoder(selection=0) as d:
   base=d.metrics()['live_bytes']
   for unused in range(100):
    d.feed(table()+push(b'abc')[0]+op(0x65)+op(0x69,2)+op(2));d.reset()
    self.assertEqual(d.metrics()['live_bytes'],base);self.assertEqual(d.metrics()['live_nodes'],0)

 def test_long_push_at_entire_message_boundary_and_oversize_message(self):
  # 524288 14-bit words fill exactly one allowed 1MiB DATA; decoded padding
  # is an extra byte even when bit count is divisible by eight (SDK behavior).
  words=1024**2//2;blob=b'\0\x80'*(words-1)+b'\0\xc0'
  with n.Decoder(selection=0) as d:
   d.feed(table());d.feed(blob,2);d.feed(op(2),3);d.finish()
   self.assertEqual(d.rows[0]['values'],[b'\0'*(words*14//8+1)])
   self.assertEqual(d.metrics()['max_value_bytes'],917505)
   with self.assertRaises(n.NativeError):d.feed(blob+b'\0')

 def test_shared_dag_expansion_fails_bounded_and_preserves_prefix(self):
  payload=table()+op(0x68)+op(2)+push(b'a')[0]+(op(0x65)+op(0x69,2))*30+op(2)
  with n.Decoder(selection=0) as d:
   with self.assertRaises(n.NativeError):d.feed(payload)
   self.assertEqual(len(d.rows),1);self.assertEqual(d.rows[0]['values'],[None])
   self.assertLess(d.metrics()['peak_nodes'],100)

 def test_source_sized_push_and_long_value_across_arbitrary_DATA(self):
  # One opcode can span DATA. Its limit derives from the whole confirmed source,
  # not an unrelated per-string constant or the size of one transport DATA.
  words=16*1024**2//2
  with n.Decoder(selection=0) as d:
   for i in range(16):
    blob=b'\0\x80'*(1024**2//2)
    if i==15:blob=blob[:-2]+b'\0\xc0'
    d.feed(blob,i+1)
   d.finish();self.assertEqual(d.metrics()['max_value_bytes'],words*14//8+1)
   self.assertLessEqual(d.metrics()['peak_live_bytes'],d.capacity.live_bytes)
  raw=b'\0\x80'*(3*1024**2//2-1)+b'\0\xc0'
  with n.Decoder(selection=0) as d:
   d.feed(table())
   for seq,start in enumerate(range(0,len(raw),127),2):d.feed(raw[start:start+127],seq)
   d.feed(op(2),99999);d.finish()
   self.assertEqual(d.rows[0]['values'],[b'\0'*(3*1024**2//2*14//8+1)])
   self.assertGreater(d.metrics()['peak_carry_bytes'],1024**2)

 def test_frame_adapter_retains_confirmed_windows_on_native_limit_failure(self):
  result=n.capture_frame_stats(PUBLIC/CASES[0][1]/'evidence',3040,capacity=n.Capacity(selected_rows=130))
  self.assertEqual(result['status'],'coverage_insufficient');self.assertEqual(result['error']['code'],'selected_rows')
  self.assertGreater(len(result['records']),0);self.assertGreater(len(result['window_analysis']['windows']),0)
  self.assertTrue(result['error']['confirmed_target_prefix_retained'])
  self.assertEqual(result['source_hashes_before'],result['source_hashes_after'])

 def test_no_matching_target_is_not_certified_zero_or_complete_frame_coverage(self):
  result=n.capture_frame_stats(PUBLIC/CASES[0][1]/'evidence',999999)
  self.assertEqual(result['decode_status'],'completed');self.assertEqual(result['status'],'coverage_insufficient')
  self.assertEqual(result['records'],[]);self.assertEqual(result['actual_presented'],'not_proven')

 def test_seeded_malformed_streams_and_callback_cancel_recover(self):
  rng=random.Random(176)
  with n.Decoder(selection=0) as d:
   for unused in range(5000):
    d.reset()
    try:d.feed(rng.randbytes(rng.randrange(65)));d.finish()
    except (n.NativeError,UnicodeError):pass
   d.reset()
   def cancel_after_one(row):d.rows.append(row);d.cancel()
   d.on_row=cancel_after_one
   with self.assertRaises(n.NativeError) as caught:d.feed(table()+op(0x68)+op(2)+op(0x68)+op(2))
   self.assertEqual(caught.exception.code,'cancelled');self.assertEqual(len(d.rows),1)
   d.reset();d.on_row=None;d.feed(table()+op(0x68)+op(2));d.finish();self.assertEqual(len(d.rows),1)

 def test_python_output_sink_exhaustion_retains_serialized_row_prefix(self):
  # Report/IPC budgets remain host/Python responsibilities. A bounded sink can
  # reject the next whole row without replacing its already committed prefix.
  class OutputLimit(Exception):code='output_budget'
  rows=[];used=0;limit=8*1024**2
  def sink(row):
   nonlocal used
   encoded=json.dumps({'value_hex':row['values'][0].hex()}).encode()
   if used+len(encoded)>limit:raise OutputLimit('Python output budget exceeded')
   used+=len(encoded);rows.append(encoded)
  blob=b'\xff\xbf'*299999+b'\xff\xff'
  with n.Decoder(selection=0,on_row=sink) as d:
   d.feed(table());d.feed(blob)
   with self.assertRaises(OutputLimit):d.feed((op(0x65)+op(2))*16)
   self.assertGreater(len(rows),0);self.assertLessEqual(used,limit)
   self.assertEqual(d.metrics()['error_code'],12)

 def test_all_five_real_confirmed_streams_are_byte_and_window_equivalent(self):
  from pymobiledevice3.services.dvt.instruments.tap import Tap
  from pymobiledevice3.services.dvt.instruments.activity_trace_tap import ActivityTraceTap
  from perfcollectios import frame_presented_stats as m
  with patch.object(Tap,'_service_ref',side_effect=AssertionError('No device')) as connect:
   # C must never call the existing Python bytecode feed/VM.
   with m.reader_module() as reader:
    with patch.object(ActivityTraceTap,'_parse',side_effect=AssertionError('Python VM forbidden')):
     for name,case,pid,baseline in CASES:
      with self.subTest(case=name):
       result=n.capture_frame_stats(PUBLIC/case/'evidence',pid);expected=json.loads((baseline/'stats.json').read_bytes())
       self.assertEqual(result['status'],'completed',result['error']);self.assertEqual(result['original_derivation_status'],'failed')
       self.assertEqual(result['source_hashes_before'],result['source_hashes_after'])
       for key in ('records','native_argument_rows','metadata','window_analysis'):self.assertEqual(result[key],expected[key])
       self.assertEqual(result['metrics']['carry_bytes'],0);self.assertEqual(result['provider'],None)
   connect.assert_not_called()

 def test_home_large_values_complete_bytes_and_original_reference_sha(self):
  source=PUBLIC/private_reference('capture_case_14')
  expected={32712:'25c19302ccbb1783988d2189f71d29f53397c54134ee1340354434abe29b425c',
            23582:'776e556063d513a7ded4abcf1717696927dc8e86b7720a82e65d7b25e2826575'}
  from perfcollectios import frame_presented_stats as m
  found=[]
  def leaves(x):
   if type(x) is bytes:
    if len(x)>8192:found.append((len(x),hashlib.sha256(x).hexdigest()))
   elif isinstance(x,list):
    for item in x:leaves(item)
  with m.reader_module() as reader,n.Decoder(selection=2) as d:
   prepared=reader._prepare_source(source,reader._load_json(source/'manifest.json',1024**2,'manifest'),reader.Limits())
   with (source/'payloads.bin').open('rb') as stream:
    for e in prepared['index']:
     if e['kind']!='data':continue
     ref=e['raw_ref'];stream.seek(ref['offset']);blob=stream.read(ref['length']);self.assertEqual(m.sha(blob),ref['sha256'])
     if not blob.startswith(b'bplist'):d.feed(blob,ref['seq'])
   d.finish()
   for row in d.rows:leaves(row['values'])
   self.assertEqual(sorted(found),sorted(list(expected.items())*2));self.assertEqual(d.metrics()['selected_rows'],4)

if __name__=='__main__':unittest.main()
