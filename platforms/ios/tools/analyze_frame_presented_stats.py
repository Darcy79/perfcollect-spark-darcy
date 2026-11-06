"""Inspect confirmed process aggregate frame signposts; default describe is device-free."""
import argparse,json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from perfcollectios.frame_presented_stats import Limits,analyze,describe
def main(argv=None):
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('--describe',action='store_true');p.add_argument('--source');p.add_argument('--pid',type=int);p.add_argument('--output')
 p.add_argument('--scan-profile',choices=('default','high-rate'),default='default',help='Signpost/argument scan rows: default 32768; explicit high-rate 65536. Other safety limits unchanged.')
 p.add_argument('--parser-profile',choices=('default','value-32k'),default='default',help='Offline native byte value ceiling: default 8192; explicit value-32k 32768. Reader file/SDK/source unchanged.')
 a=p.parse_args(argv)
 if a.describe or not a.source:print(json.dumps(describe(),indent=2));return 0
 if a.pid is None or not a.output:p.error('--source requires --pid and exclusive --output')
 limits=Limits(scan_rows=65536) if a.scan_profile=='high-rate' else Limits()
 r=analyze(a.source,a.pid,a.output,limits=limits,parser_profile=a.parser_profile);print(json.dumps({k:r.get(k) for k in ('analysis_status','counts','source_files_unchanged','app_fps')}))
 return 0 if r['analysis_status']=='completed' else 2
if __name__=='__main__':raise SystemExit(main())
