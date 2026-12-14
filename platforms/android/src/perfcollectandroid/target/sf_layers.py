"""Normalize SurfaceFlinger list records without changing command arguments."""
from dataclasses import dataclass
import re


_WRAPPER = "RequestedLayerState{"
_WRAPPED_NAME = re.compile(r"(.+?#\d+(?:\(BLAST\))?)(?:[ \t]+[A-Za-z]\w*=.*)?")
_HEX_PREFIX = re.compile(r"^[A-Fa-f0-9]+[ \t]+")
_SKIP_PREFIXES = (
    "ActivityRecord{", "ActivityRecordInputSink", "Input ", "InputMethod",
    "Background for ", "Bounds for ", "Dim layer", "Dim Layer", "Wallpaper",
    "Ime", "StatusBar", "NavigationBar", "Gesture", "Display Overlays",
    "ScreenDecorOverlay", "RoundCorner", "Sprite",
)


@dataclass(frozen=True)
class LayerName:
    query: str
    bare: str

    @property
    def is_surfaceview(self):
        return self.bare.startswith("SurfaceView[")

    @property
    def is_blast(self):
        return "(BLAST)" in self.bare


def parse_layer_name(raw):
    if not raw:
        return None
    name = raw.strip()
    if name.startswith(_WRAPPER):
        if not name.endswith("}"):
            return None
        match = _WRAPPED_NAME.fullmatch(name[len(_WRAPPER):-1])
        if not match:
            return None
        name = match[1]
    bare = _HEX_PREFIX.sub("", name, count=1)
    if not bare or bare.startswith(_SKIP_PREFIXES) or "ActivityRecordInputSink" in bare:
        return None
    return LayerName(name, bare)
