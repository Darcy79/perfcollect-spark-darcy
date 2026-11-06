"""Write draft adapter events from an existing raw fixture, without using HDC."""
import argparse
import json
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from perfcollectharmony.replay import replay_raw


def main(argv=None):
    parser=argparse.ArgumentParser(description='真实原文离线批次适配回放；不操作设备')
    parser.add_argument('--input',type=Path,required=True)
    parser.add_argument('--package',required=True)
    parser.add_argument('--session-id',required=True)
    parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args(argv)
    try:
        text=args.input.read_bytes().decode('utf-8')
        args.out.parent.mkdir(parents=True,exist_ok=True)
        with args.out.open('x',encoding='utf-8') as handle:
            def emit(event):
                handle.write(json.dumps(event,ensure_ascii=False,separators=(',',':'))+'\n')
                handle.flush()
            result=replay_raw(text,args.package,args.session_id,emit)
        label = 'PASS' if result.status == 'complete' else 'ERROR'
        print(f'[{label}] offline replay: {result.sample_count} samples, {result.batch_count} batches, {result.status}')
        return 0 if result.status=='complete' else 2
    except (OSError,ValueError,RuntimeError) as exc:
        print(f'[ERROR] {exc}',file=sys.stderr);return 2


if __name__=='__main__':raise SystemExit(main())
