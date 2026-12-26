"""NvidiaGpu — detects NVIDIA GPU and driver status."""

from dataclasses import dataclass, field
from typing import Optional, List

from zeropoint_agent.inode import INode, NodeResult
from zeropoint_agent.nodes._process import run_bounded

PROBE_TIMEOUT = 5
PROBE_GRACE = 1.0


def _probe(command, require_success: bool = False) -> Optional[str]:
    """stdout of a bounded probe; None when missing or timed out."""
    result = run_bounded(command, PROBE_TIMEOUT, grace=PROBE_GRACE)
    if result.timed_out or result.not_found:
        return None
    if require_success and result.returncode != 0:
        return None
    return result.stdout


@dataclass
class GpuInfo:
    name: str
    memory_mb: int = 0
    uuid: str = ""


@dataclass
class NvidiaGpuResult:
    detected: bool = False
    driver_loaded: bool = False
    version: Optional[str] = None
    gpus: List[GpuInfo] = field(default_factory=list)


def _detect() -> bool:
    if "NVIDIA" in (_probe(["lspci"]) or ""):
        return True
    return _driver_ok()


def _driver_ok() -> bool:
    return _probe(["nvidia-smi"], require_success=True) is not None


def _query() -> tuple:
    """Query driver version and GPU list."""
    version = None
    gpus = []
    out = _probe(
        ["nvidia-smi", "--query-gpu=driver_version,name,memory.total,uuid",
         "--format=csv,noheader,nounits"],
        require_success=True)
    try:
        if out is not None:
            for line in out.strip().split("\n"):
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 4:
                    if not version:
                        version = parts[0]
                    gpus.append(GpuInfo(
                        name=parts[1],
                        memory_mb=int(float(parts[2])) if parts[2] else 0,
                        uuid=parts[3],
                    ))
    except Exception:
        pass
    return version, gpus


@dataclass
class NvidiaGpu(INode[None, NvidiaGpuResult]):

    def resolve(self, input: None) -> NodeResult[NvidiaGpuResult]:
        if not _detect():
            return NodeResult.skipped("No NVIDIA GPU")
        if _driver_ok():
            version, gpus = _query()
            return NodeResult.success_skip(NvidiaGpuResult(True, True, version, gpus))
        return NodeResult.success(NvidiaGpuResult(True, False))

    def remove(self, input: None) -> NodeResult[NvidiaGpuResult]:
        return NodeResult.success()
