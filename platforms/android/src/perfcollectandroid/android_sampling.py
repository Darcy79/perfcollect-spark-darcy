"""Android-only raw frame and probe projection into sample recording."""
import time
from perfcollect.capture.sampling import sample_metric_once


SF_FRAMES = "_sf_frames"


def project_android_recording(key, value, recording):
    frames = value.pop("_raw_frames", None)
    if key == "gpu":
        recording["backend"] = "adb_gpu_shell"
    if key == "fps":
        probe_recording = value.pop("_fps_probe_recording", None)
        if probe_recording is not None:
            recording["backend"] = "device_fps_probe"
            recording["probe"] = probe_recording["probe"]
            recording["clock_anchor"] = probe_recording["clock_anchor"]
            recording["timing"].update({k: probe_recording[k] for k in ("device_started_ns", "device_completed_ns")})
        recording["frames"] = frames or {
            "available": False, "reason": value.get("error") or "gfxinfo_aggregate_only"}
        if frames and frames.get("source") == "surfaceflinger_latency":
            value[SF_FRAMES] = frames


def android_record_sink(record):
    def sink(key, value, target, recording):
        if SF_FRAMES in value:
            value = {name: field for name, field in value.items() if name != SF_FRAMES}
        record(key, value, target, recording)
    return sink


def sample_android_metric_once(target_context, mailbox, key, clock=time.time):
    return sample_metric_once(target_context, mailbox, key, clock,
                              record_projector=project_android_recording)
