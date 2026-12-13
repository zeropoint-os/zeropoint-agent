"""ShellScript — run cancellable commands as durable DAG jobs."""

from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from zeropoint_agent.inode import INode, NodeResult, ResolveMode, SystemdUnit
from zeropoint_agent.nodes._systemd import MARKER_DIR

logger = logging.getLogger(__name__)


@dataclass
class ShellScriptResult:
    exec_cmd: str
    verify_cmd: str
    exit_code: Optional[int] = None
    stdout: str = ""
    stderr: str = ""
    verified: bool = False


def _safe_name(command: str) -> str:
    name = command.split("/")[-1].split()[0]
    return re.sub(r"[^a-zA-Z0-9-]", "-", name)


def _environment(extra: Dict[str, str]) -> Optional[Dict[str, str]]:
    return {**os.environ, **extra} if extra else None


@dataclass
class ShellScript(INode[None, ShellScriptResult]):
    """Run and verify a command, durably in LIVE mode."""

    exec_cmd: str = ""
    verify_cmd: str = "/bin/true"
    description: str = ""
    timeout: int = 300
    marker: Optional[str] = None
    env: Dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.description:
            self.description = self.exec_cmd

    def _run(self, command: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=self.timeout,
            env=_environment(self.env),
        )

    def _result(
        self,
        process: subprocess.CompletedProcess,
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

    def resolve(self, input, mode: ResolveMode) -> NodeResult[ShellScriptResult]:
        if mode == ResolveMode.MOCK:
            return NodeResult.success(ShellScriptResult(
                exec_cmd=self.exec_cmd,
                verify_cmd=self.verify_cmd,
                exit_code=0,
                verified=True,
            ))
        process = self._run(self.exec_cmd)
        result = self._result(process)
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
        verification = self._run(self.verify_cmd)
        result.verified = verification.returncode == 0
        if result.verified:
            return NodeResult.success(result)
        return (
            NodeResult.pending_reboot(result)
            .add_unit(SystemdUnit(
                name=f"zeropoint-{_safe_name(self.exec_cmd)}",
                description=f"ZeroPoint: {self.description}",
                exec_start=self.verify_cmd,
                timeout_sec=self.timeout,
                condition_path_not_exists=(
                    f"{MARKER_DIR}/.zeropoint-{_safe_name(self.exec_cmd)}"
                ),
            ))
        )

    def verify(self, mode: ResolveMode) -> NodeResult[ShellScriptResult]:
        if mode == ResolveMode.MOCK:
            return NodeResult.success(ShellScriptResult(
                exec_cmd=self.exec_cmd,
                verify_cmd=self.verify_cmd,
                verified=True,
            ))
        try:
            process = self._run(self.verify_cmd)
            result = self._result(
                process,
                verified=process.returncode == 0,
            )
            return (
                NodeResult.success(result)
                if result.verified
                else NodeResult.pending_reboot(result)
            )
        except Exception as error:
            return NodeResult.failed(str(error), ShellScriptResult(
                exec_cmd=self.exec_cmd,
                verify_cmd=self.verify_cmd,
            ))

    def remove(self, mode: ResolveMode) -> NodeResult[ShellScriptResult]:
        return NodeResult.success()
