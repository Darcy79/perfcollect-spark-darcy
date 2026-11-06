"""Verify a saved receive-audit journal against original Activity archive, offline."""
import argparse
import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audit',type=Path);parser.add_argument('--source',type=Path)
    args=parser.parse_args()
    if args.audit is None and args.source is None:print(json.dumps({'device_operations':False,'requires':'--audit DIRECTORY --source activity-long'}))
    elif args.audit is None or args.source is None:parser.error('--audit and --source are both required')
    else:
        from perfcollectios.receive_audit_verify import verify_receive_archive
        print(json.dumps(verify_receive_archive(args.audit,args.source),ensure_ascii=False))
