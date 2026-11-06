"""Read confirmed Activity DATA for finite App-ownership counterexamples."""
import argparse,json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from perfcollectios.frame_ownership_audit import analyze,describe

def main(argv=None):
 parser=argparse.ArgumentParser(description=__doc__)
 parser.add_argument('--describe',action='store_true');parser.add_argument('--source');parser.add_argument('--pid',type=int);parser.add_argument('--output')
 args=parser.parse_args(argv)
 if args.describe or not args.source:print(json.dumps(describe(),indent=2));return 0
 if args.pid is None or not args.output:parser.error('--source requires --pid and exclusive --output')
 result=analyze(args.source,args.pid,args.output)
 print(json.dumps({k:result.get(k) for k in ('analysis_status','passes','candidate_count','matrix_counts','source_files_unchanged','app_fps')},ensure_ascii=False))
 return 0 if result['analysis_status']=='completed' else 2

if __name__=='__main__':raise SystemExit(main())
