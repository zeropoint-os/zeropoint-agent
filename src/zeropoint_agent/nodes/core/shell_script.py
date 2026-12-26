"""ShellScript — idempotently run a command until its verify command passes."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Dict, Optional

from zeropoint_agent.inode import INode, NodeResult
from zeropoint_agent.nodes._process import (
    BoundedResult,
    run_bounded,
    subprocess_timeout,
)
from zeropoint_agent.nodes._systemd import MARKER_DIR

logger = logging.getLogger(__name__)

SHELL = "/bin/sh"
# ``sh`` exit codes for a command it could not find or execute.
_NOT_RUNNABLE = {126: "is not executable", 127: "was not found"}


@dataclass
class ShellScriptResult:
    exec_cmd: str
    verify_cmd: str
    exit_code: Optional[int] = None
    stdout: str = ""
    stderr: str = ""
    verified: bool = False


@dataclass
class ShellScript(INode[None, ShellScriptResult]):
    """Run a command unless its verify command already passes.

    ``verify_cmd`` exiting 0 means converged; any other exit means the
    command must run. A verification that times out or cannot run (shell or
    command missing) is an error and the command is not run.

    Both commands run as ``/bin/sh -c`` in their own process group, bounded
    by ``timeout`` seconds (``-1``: no limit); on timeout the whole process
    tree is killed. If the command succeeds but verification still fails,
    the node reports PENDING_REBOOT; the Resolve re-runs it after the machine
    restarts.
    """

    exec_cmd: str = ""
    verify_cmd: str = "/bin/true"
    description: str = ""
    timeout: int = 300
    marker: Optional[str] = None
    env: Dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.description:
            self.description = self.exec_cmd

    def _run(self, command: str) -> BoundedResult:
        return run_bounded(
            [SHELL, "-c", command], self.timeout, self.env or None,
        )

    def _result(
        self,
        process: BoundedResult,
        *,
        verified: bool = False,
    ) -> ShellScriptResult:
        return ShellScriptResult(
            exec_cmd=self.exec_cmd,
            verify_cmd=self.verify_cmd,
            exit_code=process.returncode,
            stdout=process.stdout.strip()[-500:] if process.stdout else "",
            stderr=process.stderr.strip()[-500:] if process.stderr else "",
            verified=verified,
        )

    def _unrunnable(self, process: BoundedResult, what: str) -> Optional[str]:
        """Why ``process`` produced no usable answer, or None."""
        if process.timed_out:
            return (
                f"{what} timed out after {self.timeout}s; its process tree "
                "was terminated. Retrying is safe."
            )
        if process.not_found:
            return f"{what} could not run: {SHELL} not found"
        reason = _NOT_RUNNABLE.get(process.returncode)
        if reason:
            return (
                f"{what} could not run: command {reason} "
                f"(exit {process.returncode}): {process.stderr[-500:]}"
            )
        return None

    def resolve(self, input) -> NodeResult[ShellScriptResult]:
        try:
            subprocess_timeout(self.timeout)
        except ValueError as error:
            return NodeResult.failed(str(error))
        if not self.exec_cmd.strip():
            return NodeResult.failed("exec_cmd is empty")

        check = self._run(self.verify_cmd)
        error = self._unrunnable(check, "verify command")
        if error:
            # Convergence is unknown: running the command blindly is unsafe.
            return NodeResult.failed(
                f"{error}; exec command not run", self._result(check),
            )
        if check.returncode == 0:
            return NodeResult.success(self._result(check, verified=True))

        process = self._run(self.exec_cmd)
        result = self._result(process)
        error = self._unrunnable(process, "exec command")
        if error:
            return NodeResult.failed(error, result)
        if process.returncode != 0:
            return NodeResult.failed(
                f"Command failed (exit {process.returncode}): {result.stderr}",
                result,
            )
        if self.marker:
            marker_path = f"{MARKER_DIR}/{self.marker}"
            os.makedirs(os.path.dirname(marker_path), exist_ok=True)
            with open(marker_path, "w", encoding="utf-8"):
                pass
        check = self._run(self.verify_cmd)
        error = self._unrunnable(check, "verify command")
        if error:
            return NodeResult.failed(
                f"exec command succeeded but {error}", result,
            )
        result.verified = check.returncode == 0
        if result.verified:
            return NodeResult.success(result)
        return NodeResult.pending_reboot(result)

    def remove(self, input) -> NodeResult[ShellScriptResult]:
        return NodeResult.success()
