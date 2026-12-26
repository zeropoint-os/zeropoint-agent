"""MountDir — creates a directory on a mounted filesystem."""

import logging
import os
from dataclasses import dataclass

from zeropoint_agent.inode import INode, NodeResult
from zeropoint_agent.nodes.hw.mount import MountResult

logger = logging.getLogger(__name__)


@dataclass
class MountDirResult:
    """Contract for a path/directory node."""
    path: str
    mode: str = "0755"
    is_dir: bool = True


@dataclass
class MountDir(INode[MountResult, MountDirResult]):
    """Creates a directory on a mounted filesystem."""

    path: str
    mode: str = "0755"

    def resolve(self, input: MountResult) -> NodeResult[MountDirResult]:
        result = MountDirResult(path=self.path, mode=self.mode)
        try:
            os.makedirs(self.path, mode=int(self.mode, 8), exist_ok=True)
            return NodeResult.success(result)
        except Exception as e:
            return NodeResult.failed(str(e), result)

    def remove(self, input: MountResult) -> NodeResult[MountDirResult]:
        # Don't rm -rf from a node
        return NodeResult.success()
