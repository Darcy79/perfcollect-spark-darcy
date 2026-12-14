"""Host-side policy for direct-application batch capture (no device commands)."""
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class ApplicationCapturePolicy:
    # Return an error string or None; validation does not establish device identity.
    target_error: Callable[[str, str], str | None]
    connection_label: str
    target_prompt: str
