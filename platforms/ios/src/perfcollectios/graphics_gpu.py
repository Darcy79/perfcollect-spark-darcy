"""Opt-in interpretation of Apple-named utilization counters, without calibration."""
import math
from .graphics_source import GPU_FIELDS

APPLE_DEFINITION="https://developer.apple.com/library/archive/documentation/3DDrawing/Conceptual/OpenGLES_ProgrammingGuide/ToolsOverview/ToolsOverview.html"
APPLE_PERCENT="https://developer.apple.com/videos/play/wwdc2014/602/?time=2406"

def utilization_metrics(candidates,*,synthetic,source_version):
    metrics={}
    for field,key,label in GPU_FIELDS:
        candidate=candidates.get(key,{})
        value=candidate.get("native_value")
        present=candidate.get("availability")!="unsupported" and bool(candidate)
        valid=type(value) in (int,float) and 0<=value<=100 and math.isfinite(value)
        availability="supported" if valid else ("unsupported" if not present else "temporarily_unavailable" if candidate.get("availability")=="temporarily_unavailable" else "unknown")
        metrics[key]={"value":value if valid else None,"display_name":label.replace(" candidate",""),
            "unit":"%","scope":"device","source":"synthetic_fixture" if synthetic else "pymobiledevice3.graphics."+field,
            "source_version":source_version,"statistic":"source_utilization_percent","scale":"percent_0_100",
            "window":{"value":None,"unit":"s","reason":"Native GPU measurement window is not reported or calibrated"},
            "availability":availability,"quality":("synthetic" if synthetic else "unverified") if valid else "missing",
            "semantic_status":"synthetic_only" if synthetic else "source_defined_unverified",
            "native_field":field,"native_python_type":candidate.get("native_python_type"),"native_value":value,
            "reason":"Apple-named percentage counter, unchanged scale; iOS26 driver/window and accuracy uncalibrated" if valid else "Native counter absent, null, invalid, or outside named percentage range; no clamping or zero substitution",
            "attribution":"Device/graphics engine; no process or mini-program attribution",
            "engine":"device" if key=="gpu.device_utilization" else "renderer" if key=="gpu.renderer_utilization" else "tiler",
            "semantic_basis":{"definition":APPLE_DEFINITION,"percent_scale":APPLE_PERCENT,
                "mapping":"Observed exact native names mapped to historical Apple utilization definitions; current driver implementation unverified"}}
    return metrics
