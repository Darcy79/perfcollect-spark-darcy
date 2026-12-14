import sys
import unittest
from perfcollect.capture.platform_live import LiveBatchProjection

def sample(t,value,unit='widgets'):
    return {'source_timestamp':{'value':t,'unit':'ms'},'metrics':{'custom':{'value':value,'unit':unit}}}

class LiveProjectionTests(unittest.TestCase):
    def assert_network_totals(self, platform, samples, expected):
        from perfcollect.reports.platform_export import chart_report_rows, render_platform_html
        import json
        live = LiveBatchProjection(len(samples))
        for i, point in enumerate(samples):
            state = live.accept([point], i)
        self.assertEqual(state['platform_session_aggregates']['network_totals'], expected)
        events = [{'event':'meta','format':'perfcollect-platform-v1','platform':platform},
                  {'event':'sample_batch','payload':{'samples':samples}},
                  {'event':'session_end','payload':{'status':'complete'}}]
        rows = chart_report_rows(events, compact=True)
        self.assertEqual(rows[0]['network_totals'], expected)
        html = render_platform_html(events)
        data = html.split('<script id="report-data" type="application/json">', 1)[1].split('</script>', 1)[0]
        model = json.loads(data)
        self.assertEqual(model['meta']['network_totals'], expected)
        for points in (state['platform_series'], rows[1]['payload']['samples'], model['samples']):
            for direction, total in expected.items():
                values = [p['network_windows'][direction][1] for p in points if direction in p.get('network_windows', {})]
                self.assertEqual(sum(values) if values else None, total)

    def test_ios_network_deltas_reset_per_direction_and_process_instance(self):
        def point(t, up, down, instance='first'):
            fields = {'tx':up, 'rx':down}
            return {'source_timestamp':{'unit':'s','value':t}, 'observation_mode':'metric_update',
                    'target':{'process_id':17,'process_instance':{'value':instance}},
                    'metrics':{f'network.process_{direction}_bytes':{
                        'value':v, 'unit':'bytes', 'statistic':'cumulative_counter', 'scope':'process',
                        'source':f'pymobiledevice3.network_statistics.net.{direction}.bytes'
                    } for direction,v in fields.items()}}
        points = [point(0, 350, 900), point(1, 450, 950), point(2, 5, None),
                  point(3, 10, 1100), point(4, 1000, 2000, 'new'), point(5, 1000, 2500, 'new')]
        points.insert(1, sample(500, 12))
        self.assert_network_totals('ios', points, {'up':105, 'down':550})

    def test_harmony_network_integrates_only_observed_native_rates(self):
        def point(t, rate):
            return {'source_timestamp':{'unit':'ms','value':t}, 'metrics':{
                'net_up_delta':{'value':rate, 'unit':'bytes/s','statistic':'native_rate',
                                'source':'SP_daemon.networkUp','scope':'device'},
                'net_down_delta':{'value':8192, 'unit':'bytes','source':'legacy','scope':'device'}}}
        points = [point(0, 200), point(500, 400), point(1000, None), point(1500, 400),
                  point(1700, 500), point(6000, 500), point(7000, 0)]
        self.assert_network_totals('harmonyos', points, {'up':300, 'down':None})
        from perfcollect.metrics.network_traffic import NetworkTraffic
        traffic = NetworkTraffic()
        for item in points:
            traffic.add(item)
        for stamp in (None, {'unit':[], 'value':9000}, {'unit':'ms', 'value':'bad'}):
            traffic.add({'source_timestamp':stamp, 'metrics':{'net_up_delta':{'value':2}}})
        traffic.add({'source_timestamp':{'unit':'ms', 'value':9000}, 'metrics':{'net_down_delta':'bad'}})
        traffic.add(point(9500, 500))
        self.assertEqual(traffic.totals['up'], 300)
        traffic.add(point(10000, 500))
        self.assertEqual(traffic.totals, {'up':550, 'down':None})

    def test_render_attribution_can_expire_while_the_recorded_process_is_stable(self):
        def observation(t, instance, scope):
            row = sample(t, 10)
            row['target'] = {'recording_process_instance': instance}
            row['metrics']['custom']['scope'] = scope
            return row
        live = LiveBatchProjection()
        live.accept([observation(1, 'first', 'wechat_render_subprocess')], 0)
        state = live.accept([observation(2, 'first', 'wechat_process_unattributed')], 1)
        self.assertEqual(state['platform_changed_metrics'], [])
        self.assertTrue(state['platform_latest']['custom']['attribution_varied'])
        state = live.accept([observation(3, 'second', 'wechat_process_unattributed')], 2)
        self.assertEqual(state['platform_changed_metrics'], ['custom'])

    def test_session_totals_survive_eviction_and_preserve_missing_weights(self):
        live = LiveBatchProjection(1)
        def weighted(t, v, weight):
            item = sample(t, v)
            item['metrics']['custom']['aggregation'] = {'weight': weight}
            return item
        state = live.accept([weighted(1, .1, 1), weighted(2, .2, 3), weighted(3, None, 0)], 0)
        self.assertEqual(len(state['platform_series']), 1)
        aggregate = state['platform_session_aggregates']['custom']
        self.assertEqual(aggregate['count'], 2)
        self.assertAlmostEqual(aggregate['sum'], .3)
        self.assertAlmostEqual(aggregate['weighted_sum'] / aggregate['weight'], .175)
        self.assertEqual(aggregate['positive_count'], 2)
        self.assertFalse(aggregate['missing_weights'])
        state['platform_session_aggregates']['custom']['sum'] = 999
        state = live.accept([weighted(4, 0, 2)], 1)
        self.assertAlmostEqual(state['platform_session_aggregates']['custom']['sum'], .3)
        self.assertEqual(state['platform_session_aggregates']['custom']['positive_count'], 2)
        state = live.accept([sample(5, .4)], 2)
        self.assertTrue(state['platform_session_aggregates']['custom']['missing_weights'])
        self.assertEqual(LiveBatchProjection().aggregates, {})

    def test_device_cpu_count_uses_observed_source_without_mutating_report(self):
        from perfcollect.capture.platform_live import device_cpu_observation
        device={'model':'fixture'}
        point={'metrics':{'cpu.process_percent_of_device_capacity':{
            'cpu_count':6,'cpu_count_source':'pymobiledevice3.sysmontap.CPUCount'}}}
        self.assertEqual(device_cpu_observation(device,[point])['cpu_count'],6)
        from perfcollect.reports.platform_export import ChartMetricPacker
        packer = ChartMetricPacker()
        unknown = {'sample_id': 'first', 'metrics': {}}
        points = [unknown, dict(point, sample_id='second')]
        packed = [packer.pack(item) for item in points]
        self.assertEqual(device_cpu_observation(device, points),
                         device_cpu_observation(device, packed, chart_templates=packer.templates))
        self.assertNotIn('cpu_count',device)
        point['metrics']['cpu.process_percent_of_device_capacity']['cpu_count']=True
        self.assertNotIn('cpu_count',device_cpu_observation(device,[point]))
        point['metrics']['cpu.process_percent_of_device_capacity'].update(cpu_count=8,cpu_count_source='unknown')
        self.assertNotIn('cpu_count',device_cpu_observation(device,[point]))

    def test_sample_cadence_and_delivery_cadence_are_separate(self):
        live = LiveBatchProjection()
        live.accept([sample(i*1000,i) for i in range(10)], 100,
                    received_monotonic_ns=1000000000, persist_ms=2)
        state = live.accept([sample(i*1000,i) for i in range(10,20)], 1,
                            received_monotonic_ns=14000000000, persist_ms=3)
        self.assertEqual(state['platform_source_interval_ms'], 1000)
        self.assertEqual(state['platform_arrival_interval_ms'], 13000)
        self.assertEqual(state['platform_persist_ms'], 3)

    def test_one_sample_batches_publish_immediately_and_keep_target_snapshot(self):
        live=LiveBatchProjection()
        item=sample(0,7);item['target']={'app_id':'com.host','process_id':42,'process_instance':{'status':'unverified'}}
        first=live.accept([item],0,received_monotonic_ns=0)
        self.assertEqual(first['platform_series'][0]['values']['custom'],7)
        self.assertIsNone(first['platform_arrival_interval_ms'])
        item['target']['process_instance']['status']='modified'
        self.assertEqual(first['platform_target']['process_instance']['status'],'unverified')
        second=live.accept([sample(1000,8)],1,received_monotonic_ns=1000000000)
        self.assertEqual(second['platform_batches'],2)
        self.assertEqual(second['platform_arrival_interval_ms'],1000)

    def test_high_rate_projection_keeps_origin_and_reports_eviction(self):
        live = LiveBatchProjection()
        for i in range(0, 1800, 10):
            state = live.accept([sample(j * 1000 / 60, j) for j in range(i, i + 10)], i)
        self.assertEqual(len(state['platform_series']), 1200)
        self.assertEqual(state['platform_display_omitted'], 600)
        self.assertEqual(state['platform_origin'], 0)
        self.assertEqual(state['platform_series'][-1]['values']['custom'], 1799)

    def test_retains_bounded_latest_points_without_changing_batch(self):
        live=LiveBatchProjection(2)
        samples=[sample(i,i) for i in range(4)]
        state=live.accept(samples,10)
        self.assertEqual([p['time'] for p in state['platform_series']],[2,3])
        self.assertEqual(len(samples),4)
        self.assertEqual(state['platform_batches'],1)
        self.assertEqual(state['platform_last_batch_at'],10)

    def test_missing_reasons_belong_to_one_window_and_are_bounded(self):
        from copy import deepcopy
        points = [sample(0, 0), sample(1000, None), sample(2000, None), sample(3000, 4)]
        points[0]['metrics']['custom']['reason'] = 'old reason'
        points[1]['metrics']['custom'].update(reason_code='reset', reason='more detail')
        points[2]['metrics']['custom']['reason'] = 'x' * 200
        original = deepcopy(points)
        series = LiveBatchProjection(4).accept(points, 0)['platform_series']
        self.assertEqual([p.get('missingReasons') for p in series],
                         [None, {'custom':'reset'}, {'custom':'x'*128}, None])
        self.assertEqual(points, original)

    def test_missing_and_non_numeric_are_not_zero(self):
        state=LiveBatchProjection().accept([sample(1,None),sample(2,False),sample(3,[1])],10)
        self.assertEqual([p['values']['custom'] for p in state['platform_series']],[None,None,None])

    def test_changed_semantics_are_explicit(self):
        live=LiveBatchProjection()
        live.accept([sample(1,1)],10)
        state=live.accept([sample(2,1,'other')],20)
        self.assertEqual(state['platform_changed_metrics'],['custom'])
        self.assertEqual(state['platform_batches'],2)

    def test_new_session_has_no_old_history(self):
        LiveBatchProjection().accept([sample(1,1)],10)
        self.assertEqual(list(LiveBatchProjection().points),[])

    def test_sparse_updates_retain_descriptors_without_copying_old_values_into_points(self):
        live=LiveBatchProjection()
        first=sample(0,7);first['observation_mode']='metric_update'
        first_state=live.accept([first],0,readonly_status=True)
        second={'source_timestamp':{'value':500,'unit':'ms'},'observation_mode':'metric_update',
                'metrics':{'fps':{'value':60,'unit':'fps','scope':'display'}}}
        state=live.accept([second],.5)
        self.assertEqual(state['platform_latest']['custom']['value'],7)
        self.assertEqual(state['platform_latest']['custom']['display_observed_timestamp']['value'],0)
        self.assertNotIn('custom',state['platform_series'][-1]['values'])
        self.assertEqual(state['platform_series'][-1]['observation_mode'],'metric_update')
        third=sample(1000,None);third['observation_mode']='metric_update'
        state=live.accept([third],1)
        self.assertEqual(state['platform_metric_interval_ms']['custom'],1000)
        self.assertIsNone(state['platform_latest']['custom']['value'])
        self.assertEqual(first_state['platform_latest']['custom']['value'],7)
        self.assertNotIn('fps',first_state['platform_latest'])
        self.assertEqual(state['platform_metric_numeric_counts']['custom'],1)
        self.assertEqual(state['platform_metric_numeric_counts']['fps'],1)
        self.assertEqual(state['platform_latest']['fps']['display_observed_timestamp']['value'],500)

    def test_window_reason_change_is_not_a_new_measurement_definition(self):
        live=LiveBatchProjection();first=sample(0,None)
        first['metrics']['custom']['window']={'value':None,'unit':'s','reason':'warming up'}
        live.accept([first],0)
        second=sample(1000,60)
        second['metrics']['custom']['window']={'value':None,'unit':'s','reason':'native interval unknown'}
        self.assertEqual(live.accept([second],1)['platform_changed_metrics'],[])
        second['source_timestamp']['value']=2000;second['metrics']['custom']['scale']='changed'
        self.assertEqual(live.accept([second],2)['platform_changed_metrics'],['custom'])

    def test_process_disk_rates_accept_measured_windows_and_reject_definition_changes(self):
        for field in ('read', 'write'):
            key = f'io.process_disk_{field}_bytes_per_second'
            for change in ('scope', 'unit', 'source', 'window_unit'):
                with self.subTest(field=field, change=change):
                    live = LiveBatchProjection()
                    metric = {'unit': 'bytes/s', 'scope': 'process', 'source': f'/proc/<pid>/io:{field}_bytes'}
                    for t, seconds, value in ((0, None, None), (2004, 2.004, 0), (4010, 2.006, 4096)):
                        window = {'unit': 's', 'value': seconds, 'clock_domain': 'device_wall_epoch_ns' if t else None,
                                  'counter_source': 'hidumper_storage' if t else None,
                                  'clock_validation': 'host_monotonic_delta' if t else None}
                        row = {'source_timestamp': {'value': t, 'unit': 'ms'},
                               'metrics': {key: dict(metric, window=window, value=value)}}
                        state = live.accept([row], 0)
                    self.assertEqual(state['platform_changed_metrics'], [])
                    self.assertEqual([p['values'][key] for p in state['platform_series']], [None, 0, 4096])
                    self.assertEqual(state['platform_latest'][key]['window'], window)
                    if change == 'window_unit':
                        row['metrics'][key]['window']['unit'] = 'ms'
                    else:
                        row['metrics'][key][change] = 'different'
                    self.assertEqual(live.accept([row], 1)['platform_changed_metrics'], [key])
