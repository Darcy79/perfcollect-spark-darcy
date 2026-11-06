import tempfile
from pathlib import Path
import unittest
import threading
from perfcollectios.stream_archive import verify_stream_archive
from perfcollectios.stream_evidence import EvidenceSpool
from perfcollectios.transport import TransportError

class StreamArchiveTests(unittest.TestCase):
    def test_real_stream_protocol_sidecar_can_move_with_event_references(self):
        import json
        from test_persistent_stream import transport
        from perfcollectios import IOSAdapter,CaptureRequest
        with tempfile.TemporaryDirectory() as source,tempfile.TemporaryDirectory() as archive:
            events=[]
            summary=IOSAdapter(transport(source)).collect(CaptureRequest("archive-live","SYNTHETIC-DVT","invalid.synthetic.dvt",max_batches=3),
                lambda event: events.append(event) or {"durable":True},threading.Event())
            self.assertEqual(summary["status"],"complete",summary)
            refs=[]
            for event in events:
                if event["event"]=="sample_batch":
                    refs.extend(json.loads(event["payload"]["raw_evidence"]["text"])["native_evidence_ref"].values())
            refs.append(summary["stream_terminal"]["evidence_ref"])
            source_file=next(Path(source).glob("*.native.jsonl"))
            (Path(archive)/source_file.name).write_bytes(source_file.read_bytes())
            manifest=verify_stream_archive(archive,"archive-live",references=refs)
            self.assertTrue(manifest["complete"])
            self.assertEqual(manifest["references_checked"],7)

    def test_moved_archive_and_all_references_validate_without_original_path(self):
        with tempfile.TemporaryDirectory() as source,tempfile.TemporaryDirectory() as archive:
            spool=EvidenceSpool(source,"archived")
            refs=[spool.append("start",{"session_id":"archived"}),spool.append("terminal",{"terminal":{"status":"complete","session_id":"archived"}},footer=True)]
            spool.close(); target=Path(archive)/spool.path.name
            target.write_bytes(spool.path.read_bytes())
            result=verify_stream_archive(archive,"archived",references=refs)
            self.assertTrue(result["complete"])
            self.assertEqual(result["references_checked"],2)
            with self.assertRaises(TransportError): verify_stream_archive(archive,"archived",references=[{**refs[0],"offset":1}])
            raw=target.read_bytes(); target.write_bytes(raw.replace(b'complete',b'corrupt!'))
            with self.assertRaises(TransportError): verify_stream_archive(archive,"archived")

    def test_missing_terminal_is_diagnostic_only(self):
        with tempfile.TemporaryDirectory() as directory:
            spool=EvidenceSpool(directory,"partial"); spool.append("start",{"session_id":"partial"}); spool.close()
            with self.assertRaises(TransportError): verify_stream_archive(directory,"partial")
            result=verify_stream_archive(directory,"partial",allow_incomplete=True)
            self.assertFalse(result["complete"])

    def test_missing_file_is_local_io_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(TransportError) as ctx: verify_stream_archive(directory,"missing")
            self.assertEqual(ctx.exception.code,"internal_error")
            self.assertTrue(ctx.exception.evidence["local_io"])
