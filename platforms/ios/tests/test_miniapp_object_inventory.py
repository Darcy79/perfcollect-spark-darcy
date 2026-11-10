import unittest

from test_frame_emitter_audit import data, op, table
from tools._miniapp_object_inventory import ObjectInventory


class MiniappObjectInventoryTests(unittest.TestCase):
    def test_unknown_object_event_is_retained_without_message_or_template(self):
        columns = (b'process', b'name', b'format-string', b'message', b'identifier', b'scope', b'time')
        raw = table(b'os-signpost', columns)

        def row(pid, name):
            return (data(pid.to_bytes(4, 'little')) + op(0x69, 1) +
                    data(name + b'\0') + data(b'SECRET format name=remoteContextID\0') +
                    data(b'SECRET message') + data(b'\xa3\x04') + data(b'Process\0') +
                    data(b'\x09' + bytes(7)) + op(2, 0))

        with ObjectInventory([7833]) as inventory:
            inventory.observe(raw + row(7833, b'RemoteContextCommit') + row(7834, b'RemoteContextCommit'), 4)
            result = inventory.project()

        self.assertEqual(result['status'], 'observed_prefix')
        self.assertEqual(result['counts_by_pid'], {7833: 1})
        group, = result['groups']
        self.assertEqual(group['symbols'][2], 'RemoteContextCommit')
        self.assertEqual(group['named_fields'], ['remoteContextID'])
        self.assertEqual(group['examples'][0]['identifier_hex'], 'a3040000')
        self.assertNotIn('SECRET', str(result))

    def test_frame_stats_only_inventory_preserves_source_path_and_scope(self):
        columns = (b'process', b'name', b'process-image-path', b'scope', b'identifier')
        raw = table(b'os-signpost', columns)
        def row(name):
            return (data(b'\x46') + op(0x69, 1) + data(name + b'\0') +
                    data(b'/fixture/WeChat.app/WeChat\0') + data(b'Process\0') + data(b'\x05') + op(2, 0))
        with ObjectInventory([70], frame_stats_only=True) as inventory:
            inventory.observe(raw + row(b'RemoteContextCommit') + row(b'PresentedFrameStats'), 2)
            result = inventory.project()
        group, = result['groups']
        self.assertEqual(group['symbols'][2], 'PresentedFrameStats')
        example, = group['examples']
        self.assertTrue(example['process_image_path_column'])
        self.assertTrue(example['scope_column'])
        self.assertEqual(example['process_image_path'], '/fixture/WeChat.app/WeChat')
        self.assertEqual(example['scope_hex'], '50726f636573730000')

    def test_only_explicit_public_object_ids_are_retained(self):
        columns = (b'process', b'subsystem', b'category', b'format-string', b'message')
        raw = table(b'os-log', columns)
        template = b'RemoteLayerTree::commit contextID=%{public}llu layerID=%{private}llu SECRET'
        def argument(value):
            return data(b'uint64\0') + data(value.to_bytes(4, 'little')) + op(0x69, 2)
        row = (data(b'\x46') + op(0x69, 1) + data(b'com.apple.WebKit\0') +
               data(b'RemoteLayerTree\0') + data(template + b'\0') +
               argument(1187) + argument(9999) + op(0x69, 2) + op(2, 0))
        with ObjectInventory([70]) as inventory:
            inventory.observe(raw + row, 4)
            result = inventory.project()

        group, = result['groups']
        self.assertIn('RemoteLayerTree::commit', group['template_markers'])
        self.assertEqual(group['examples'][0]['explicit_public_object_ids'], {'contextID': '1187'})
        shape = group['examples'][0]['message_shape']
        self.assertEqual([item['tag'] for item in shape['items']], ['uint64', 'uint64'])
        self.assertEqual(group['format_shape']['conversion_count'], 2)
        self.assertNotIn('9999', str(result))
        self.assertNotIn('SECRET', str(result))
