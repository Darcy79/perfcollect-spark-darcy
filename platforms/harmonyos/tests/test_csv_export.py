import csv
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from perfcollectharmony.report import export_csv, ReportError


def capture(path, rows=2, end=True):
    records=[{'event':'meta','schema_version':1,'capture_mode':'session','package':'app','pid':7,'rounds':None}]
    for i in range(rows):
        records.append({'event':'sample','round':i,'ts':1000+i*1000,'proc':{'pid':7,'name':'app'},'metrics':{
            'fps':{'value':0 if i==0 else None,'unit':'fps','source':'SP_daemon.fps','scope':'process','source_version':'1.1','reason_code':None if i==0 else 'unknown_na','raw':'0' if i==0 else 'NA'},
            'network_up':{'value':311,'unit':'unknown','source':'SP_daemon.networkUp','scope':'device','raw':'311'},
            'frame_intervals_ns':{'value':[100,200],'unit':'ns','scope':'process','raw':'100;;200'},
        }})
    if end: records.append({'event':'end','status':'complete','reason':'duration','sample_count':rows})
    path.write_text('\n'.join(json.dumps(row) for row in records),encoding='utf-8')
    return records


class CsvTests(unittest.TestCase):
    def test_all_metrics_missing_zero_provenance_and_bom(self):
        with tempfile.TemporaryDirectory() as temp:
            source=Path(temp)/'capture.jsonl';capture(source)
            original=source.read_bytes(); output=export_csv(source)
            self.assertTrue(output.read_bytes().startswith(b'\xef\xbb\xbf'))
            with output.open(encoding='utf-8-sig',newline='') as f: rows=list(csv.DictReader(f))
            self.assertEqual(16,len(rows))  # six panels plus two extra metrics per sample
            fps=[row for row in rows if row['metric']=='fps']
            self.assertEqual('0',fps[0]['value']);self.assertEqual('',fps[1]['value'])
            self.assertEqual('unknown_na',fps[1]['reason_code'])
            self.assertEqual(('SP_daemon.fps','process','1.1'),(fps[0]['source'],fps[0]['scope'],fps[0]['source_version']))
            net=next(row for row in rows if row['metric']=='network_up')
            self.assertEqual('unknown',net['unit']);self.assertEqual('311',net['value'])
            intervals=next(row for row in rows if row['metric']=='frame_intervals_ns')
            self.assertEqual([100,200],json.loads(intervals['value']))
            self.assertEqual(original,source.read_bytes())
            before=output.read_bytes()
            with self.assertRaises(FileExistsError):export_csv(source)
            self.assertEqual(before,output.read_bytes())

    def test_incomplete_status_and_text_cells(self):
        with tempfile.TemporaryDirectory() as temp:
            source=Path(temp)/'capture.jsonl';records=capture(source,rows=1,end=False)
            records[0]['package']='=external()';records[1]['proc']['name']='=external()'
            records[1]['metrics']['fps']['raw']='=formula()'
            source.write_text('\n'.join(json.dumps(row) for row in records),encoding='utf-8')
            output=export_csv(source)
            with output.open(encoding='utf-8-sig') as f: rows=list(csv.DictReader(f))
            fps=next(row for row in rows if row['metric']=='fps')
            self.assertEqual(('incomplete','missing_end'),(fps['capture_status'],fps['capture_reason']))
            self.assertEqual("'=external()",fps['package']);self.assertEqual("'=formula()",fps['raw'])

    def test_late_bad_metric_does_not_publish_or_leave_temp(self):
        with tempfile.TemporaryDirectory() as temp:
            source=Path(temp)/'capture.jsonl';records=capture(source)
            records[-2]['metrics']['network_up']['value']='bad numeric value'
            source.write_text('\n'.join(json.dumps(row) for row in records),encoding='utf-8')
            with self.assertRaises(ReportError):export_csv(source)
            self.assertEqual(['capture.jsonl'],sorted(path.name for path in Path(temp).iterdir()))

    def test_write_failure_does_not_publish(self):
        with tempfile.TemporaryDirectory() as temp:
            source=Path(temp)/'capture.jsonl';capture(source)
            with patch('perfcollectharmony.report.os.fsync',side_effect=OSError('disk full')):
                with self.assertRaises(OSError):export_csv(source)
            self.assertFalse(source.with_suffix('.csv').exists())
            self.assertFalse(list(Path(temp).glob('.csv-*.tmp')))

    def test_source_changing_during_export_is_not_published(self):
        from perfcollectharmony import report
        original = report.load_capture
        calls = []
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'capture.jsonl';capture(source)
            def changing(*args, **kwargs):
                result = original(*args, **kwargs)
                calls.append(1)
                if len(calls) == 2:
                    with source.open('a', encoding='utf-8') as handle:
                        handle.write('\n')
                return result
            with patch.object(report, 'load_capture', side_effect=changing):
                with self.assertRaisesRegex(ReportError, '发生变化'):
                    export_csv(source)
            self.assertFalse(source.with_suffix('.csv').exists())
            self.assertFalse(list(Path(temp).glob('.csv-*.tmp')))

    def test_cli_csv_format(self):
        spec=importlib.util.spec_from_file_location('csv_cli',ROOT/'tools/export_report.py')
        cli=importlib.util.module_from_spec(spec);spec.loader.exec_module(cli)
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as temp,redirect_stdout(io.StringIO()):
            source=Path(temp)/'capture.jsonl';capture(source)
            self.assertEqual(0,cli.main(['--input',str(source),'--format','csv']))
            self.assertTrue(source.with_suffix('.csv').is_file())
