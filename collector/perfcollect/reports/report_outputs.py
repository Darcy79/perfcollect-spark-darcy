"""Platform-neutral export result contracts."""
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class ArtifactResult:
    kind: str
    status: str
    path: str | None = None
    reason: str | None = None

    def __post_init__(self):
        if self.status not in ("generated", "failed", "skipped", "unsupported"):
            raise ValueError("Invalid artifact status")
        if (self.status == "generated") != bool(self.path):
            raise ValueError("Only generated artifacts may have a path")


@dataclass(frozen=True)
class ReportExportResult:
    artifacts: tuple[ArtifactResult, ...]

    def to_dict(self):
        return {"artifacts": [asdict(item) for item in self.artifacts]}
