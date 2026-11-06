"""Read-only bounded display-field evidence inspection. Default: describe only."""
import argparse
import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from perfcollectios.display_frame_evidence import PROFILE,analyze,describe

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--describe',action='store_true')
    parser.add_argument('--source');parser.add_argument('--output');parser.add_argument('--profile',default=PROFILE)
    args=parser.parse_args(argv)
    if args.describe or args.source is None:
        print(json.dumps(describe(),ensure_ascii=False,indent=2));return 0
    if args.output is None:parser.error('--source requires exclusive --output')
    result=analyze(args.source,args.output,profile=args.profile)
    print(json.dumps({key:result.get(key) for key in ('analysis_status','counts','app_fps','source_files_unchanged')},ensure_ascii=False))
    return 0 if result['analysis_status']=='completed' else 2

if __name__=='__main__':raise SystemExit(main())
