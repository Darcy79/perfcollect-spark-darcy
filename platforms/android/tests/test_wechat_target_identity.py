from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from platforms.android.android_queries import AndroidQueries
from platforms.android.android_runtime import AndroidRuntime
from platforms.android.android_targets import AndroidTargetQueries
from platforms.android.target.probe import parse_ps_candidates, parse_vmrss_kb, pick_game_layer


WECHAT = "com.tencent.mm"
FIRST = "SurfaceView[com.tencent.mm/.plugin.appbrand.ui.AppBrandUI1](BLAST)#11"
SECOND = "SurfaceView[com.tencent.mm/.plugin.appbrand.ui.AppBrandUI2]#22(BLAST)"
FOREIGN = "SurfaceView[com.tencent.mm.clone/.plugin.appbrand.ui.AppBrandUI1](BLAST)#33"
PS = """  PID ARGS
   12 com.tencent.mm:appbrand1
  112 com.tencent.mm:appbrand2
  312 com.tencent.mm.clone:appbrand1
  412 com.tencent.mm:appbrand1.extra
  512 com.tencent.mm:appbrand
  612 com.tencent.mm:appbrand3 extra
"""


def stat_line(pid, ticks):
    return f"{pid} (appbrand) S " + "0 " * 10 + f"{ticks} 0"


class WeChatTargetIdentityTests(unittest.TestCase):
    def prepare(self, layers, ticks=(0, 0), ps=PS):
        initial = "\n".join(stat_line(pid, 100) for pid in (12, 112))
        later = "\n".join(stat_line(pid, 100 + n) for pid, n in zip((12, 112), ticks))
        adb = Mock()
        adb.shell.side_effect = [
            ps, "\n".join(layers), initial, later,
            "/proc/112/status:VmRSS: 2048 kB\n/proc/12/status:VmRSS: 1024 kB"]
        policy = AndroidTargetQueries(AndroidQueries)
        context = adb, "appbrand", WECHAT
        with patch("time.sleep"):
            result = policy.probe(context)
        return policy, context, result

    def test_workspace_recommends_only_a_unique_matching_wechat_renderer(self):
        wrapper = FIRST.replace("(BLAST)#11", "#10")
        lookalike = FIRST.replace("AppBrandUI1]", "AppBrandUI1Preview]")
        result = self.prepare((FOREIGN, lookalike, wrapper, FIRST), ticks=(0, 20))[2]
        self.assertEqual([candidate["pid"] for candidate in result["candidates"]], [12, 112])
        self.assertEqual([candidate["rss_mb"] for candidate in result["candidates"]], [1.0, 2.0])
        self.assertEqual(result["layer"], {"name": FIRST, "appbrand_index": 1})
        self.assertEqual((result["recommended_pid"], result["recommend_reason"]), (12, "layer_match"))
        explicit = parse_ps_candidates(PS + " 999 com.tencent.mm:appbrand12\n",
                                       "appbrand1", wechat_package=WECHAT)
        self.assertEqual([candidate[0] for candidate in explicit], [12])
        self.assertIn(312, [candidate[0] for candidate in parse_ps_candidates(PS, "appbrand")])

    def test_ambiguous_or_unproven_layer_keeps_cpu_evidence_and_manual_selection(self):
        ambiguous = self.prepare((FIRST, SECOND), ticks=(0, 20))[2]
        self.assertEqual(ambiguous["layer"], {"name": None, "appbrand_index": None})
        self.assertEqual((ambiguous["recommended_pid"], ambiguous["recommend_reason"]), (112, "busy_cpu"))
        for layers, ticks in (((FIRST, SECOND), (0, 0)), ((FIRST, SECOND), (5, 5)),
                              ((FOREIGN,), (0, 0))):
            policy, context, result = self.prepare(layers, ticks)
            self.assertIsNone(result["recommended_pid"])
            self.assertIsNone(result["recommend_reason"])
            self.assertFalse(any(candidate["recommended"] for candidate in result["candidates"]))
            chosen = result["candidates"][1]
            self.assertEqual(policy.select_token(context, chosen["selection_id"]),
                             ({"pid": 112, "name": WECHAT + ":appbrand2"}, None))

    def test_duplicate_renderers_or_pids_and_missing_indexes_are_not_layer_evidence(self):
        for other in (FIRST.replace("#11", "#44"), SECOND.replace("AppBrandUI2]", "AppBrandUI]"),
                      SECOND.replace(WECHAT + "/", WECHAT + ":appbrand1/")):
            self.assertEqual(pick_game_layer(FIRST + "\n" + other, wechat_package=WECHAT), (None, None))
        duplicate = self.prepare((FIRST,), ps=PS + " 999 com.tencent.mm:appbrand1\n")[2]
        self.assertIsNone(duplicate["layer"]["appbrand_index"])
        self.assertIsNone(duplicate["recommended_pid"])

    def test_multi_file_rss_requires_exact_proc_status_prefix(self):
        lines = "/proc/112/status:VmRSS: 9999 kB\n/proc/12/status_backup:VmRSS: 8888 kB"
        self.assertIsNone(parse_vmrss_kb(lines, 12))
        self.assertIsNone(parse_vmrss_kb("VmRSS: 9999 kB", 12, allow_unprefixed=False))
        self.assertEqual(parse_vmrss_kb("VmRSS: 1024 kB", 12), 1024)

    def test_runtime_mismatch_requires_the_same_unambiguous_layer_identity(self):
        adb = Mock()
        adb.shell.side_effect = [FOREIGN, FIRST + "\n" + SECOND, SECOND, FIRST]
        resolver = SimpleNamespace(package=WECHAT, pid=12, proc_name=WECHAT + ":appbrand1", generation=1)
        context = Mock()
        context.state.return_value = resolver
        session = SimpleNamespace(is_stopping=False, wait=Mock(side_effect=[False] * 4 + [True]))
        writer, status = Mock(), Mock()
        runtime = AndroidRuntime(adb, "fixture", session, context, None, {}, writer, Mock(),
                                 clock=lambda: 3, set_status=status, log=Mock())
        runtime._mismatch_watch()
        writer.write.assert_called_once()
        event = writer.write.call_args.args[0]
        self.assertEqual((event["pid"], event["pid_index"], event["layer_index"]), (12, 1, 2))
        self.assertEqual(status.call_count, 2)
        status.assert_called_with(mismatch=None)
