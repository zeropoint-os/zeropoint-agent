"""AmdGpu — detects AMD GPU and ROCm driver status."""

from dataclasses import dataclass
from typing import Optional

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
class AmdGpuResult:
    detected: bool = False
    driver_loaded: bool = False
    version: Optional[str] = None


def _detect() -> bool:
    out = _probe(["lspci"])
    return out is not None and "AMD" in out and ("VGA" in out or "Display" in out)


def _driver_ok() -> bool:
    return _probe(["rocm-smi"], require_success=True) is not None


def _version() -> Optional[str]:
    out = _probe(["rocm-smi", "--showdriverversion"])
    for line in (out or "").split("\n"):
        if "Driver" in line and ":" in line:
            return line.split(":")[-1].strip()
    return None


@dataclass
class AmdGpu(INode[None, AmdGpuResult]):

    def resolve(self, input: None) -> NodeResult[AmdGpuResult]:
        if not _detect():
            return NodeResult.skipped("No AMD GPU")
        if _driver_ok():
            return NodeResult.success_skip(AmdGpuResult(True, True, _version()))
        return NodeResult.success(AmdGpuResult(True, False))

    def remove(self, input: None) -> NodeResult[AmdGpuResult]:
        return NodeResult.success()
