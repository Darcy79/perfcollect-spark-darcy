"""Offline searchable process/object candidates; never connects a device."""
import argparse
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    source=p.add_mutually_exclusive_group()
    source.add_argument('--discovery',type=Path)
    source.add_argument('--replay',type=Path)
    p.add_argument('--query',default='');p.add_argument('--cursor');p.add_argument('--page-size',type=int,default=25)
    p.add_argument('--select-pids');p.add_argument('--select-objects')
    args=p.parse_args()
    if args.discovery is None and args.replay is None:
        print(json.dumps({'device_commands':False,'modes':['--discovery','--replay'],'selection':'explicit; unknown ownership allowed'}));return
    from perfcollectios.fps_candidates import ProcessCatalog,EmitterCatalog,read_json,REPORT_BYTES,packed
    catalog=ProcessCatalog.from_discovery(args.discovery) if args.discovery else EmitterCatalog(read_json(args.replay,REPORT_BYTES))
    if args.select_pids:
        if not args.discovery or args.select_objects:p.error('--select-pids requires --discovery only')
        result={'device_commands':False,'snapshot_id':catalog.snapshot,'candidates':catalog.select([int(x) for x in args.select_pids.split(',')])}
    elif args.select_objects:
        if not args.replay:p.error('--select-objects requires --replay')
        result={'device_commands':False,'snapshot_id':catalog.snapshot,'objects':catalog.select(args.select_objects.split(','))}
    else:result={'device_commands':False,**catalog.page(query=args.query,cursor=args.cursor,page_size=args.page_size)}
    raw=packed(result)
    if len(raw)>REPORT_BYTES:raise ValueError('Selection output exceeds 4MiB')
    print(raw.decode('utf-8'))


if __name__=='__main__':main()
