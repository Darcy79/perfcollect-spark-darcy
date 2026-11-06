"""Explicit UI callbacks consumed by a capture flow, without server internals."""
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class CaptureUI:
    port: int
    set_status: Callable
    add_sample: Callable
    clear_latest: Callable
    set_pending_target: Callable
    probe_candidates: Callable
    take_start_request: Callable
    set_switch_callback: Callable
    set_stop_callback: Callable
    set_shutdown_callback: Callable
    abort_label_resolve: Callable
    close_workspace: Callable
    stop: Callable
    open_browser: Callable
