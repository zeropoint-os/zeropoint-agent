"""SQLite persistence for graph intent and the durable Resolve command DAG."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence

from zeropoint_agent.graph_store import GraphStore, StoredNode

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1

_SCHEMA = r"""
CREATE TABLE nodes (id TEXT PRIMARY KEY, node_type TEXT NOT NULL, node_class TEXT NOT NULL, config_json TEXT NOT NULL CHECK(json_valid(config_json)), permissions TEXT NOT NULL DEFAULT '***' CHECK(length(permissions)=3), tags_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(tags_json)), default_property TEXT, producer_node_id TEXT REFERENCES nodes(id) ON DELETE SET NULL, created_at TEXT NOT NULL DEFAULT(strftime('%Y-%m-%dT%H:%M:%fZ','now')), updated_at TEXT NOT NULL DEFAULT(strftime('%Y-%m-%dT%H:%M:%fZ','now'))) STRICT;
CREATE TABLE edges (parent_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE, child_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE, position INTEGER NOT NULL CHECK(position>=0), PRIMARY KEY(parent_id,child_id), UNIQUE(child_id,position), CHECK(parent_id<>child_id)) STRICT;
CREATE INDEX edges_by_parent ON edges(parent_id,position,child_id);
CREATE INDEX edges_by_child ON edges(child_id,position,parent_id);
CREATE TABLE graph_metadata (singleton INTEGER PRIMARY KEY CHECK(singleton=1), desired_revision INTEGER NOT NULL DEFAULT 0, applied_revision INTEGER NOT NULL DEFAULT 0) STRICT;
INSERT INTO graph_metadata(singleton,desired_revision,applied_revision) VALUES(1,0,0);
CREATE TRIGGER nodes_revision_insert AFTER INSERT ON nodes BEGIN UPDATE graph_metadata SET desired_revision=desired_revision+1 WHERE singleton=1; END;
CREATE TRIGGER nodes_revision_update AFTER UPDATE ON nodes BEGIN UPDATE graph_metadata SET desired_revision=desired_revision+1 WHERE singleton=1; END;
CREATE TRIGGER nodes_revision_delete AFTER DELETE ON nodes BEGIN UPDATE graph_metadata SET desired_revision=desired_revision+1 WHERE singleton=1; END;
CREATE TRIGGER edges_revision_insert AFTER INSERT ON edges BEGIN UPDATE graph_metadata SET desired_revision=desired_revision+1 WHERE singleton=1; END;
CREATE TRIGGER edges_revision_delete AFTER DELETE ON edges BEGIN UPDATE graph_metadata SET desired_revision=desired_revision+1 WHERE singleton=1; END;
CREATE TABLE node_state (node_id TEXT PRIMARY KEY REFERENCES nodes(id) ON DELETE CASCADE, status TEXT NOT NULL DEFAULT 'pending', output_type TEXT, output_json TEXT CHECK(output_json IS NULL OR json_valid(output_json)), error TEXT, updated_at TEXT NOT NULL DEFAULT(strftime('%Y-%m-%dT%H:%M:%fZ','now'))) STRICT;
CREATE TABLE agent_metadata (key TEXT PRIMARY KEY, value_json TEXT NOT NULL CHECK(json_valid(value_json)), updated_at TEXT NOT NULL DEFAULT(strftime('%Y-%m-%dT%H:%M:%fZ','now'))) STRICT;
CREATE TABLE applied_graph (singleton INTEGER PRIMARY KEY CHECK(singleton=1), snapshot_json TEXT NOT NULL CHECK(json_valid(snapshot_json)), updated_at TEXT NOT NULL DEFAULT(strftime('%Y-%m-%dT%H:%M:%fZ','now'))) STRICT;
INSERT INTO applied_graph(singleton,snapshot_json) VALUES(1,'{"nodes":{}}');
CREATE TABLE resolves (id TEXT PRIMARY KEY, status TEXT NOT NULL, target_revision INTEGER NOT NULL, applied_graph_json TEXT NOT NULL CHECK(json_valid(applied_graph_json)), desired_graph_json TEXT NOT NULL CHECK(json_valid(desired_graph_json)), diff_json TEXT NOT NULL CHECK(json_valid(diff_json)), created_at TEXT NOT NULL DEFAULT(strftime('%Y-%m-%dT%H:%M:%fZ','now')), started_at TEXT, updated_at TEXT NOT NULL DEFAULT(strftime('%Y-%m-%dT%H:%M:%fZ','now')), completed_at TEXT, error_json TEXT CHECK(error_json IS NULL OR json_valid(error_json))) STRICT;
CREATE UNIQUE INDEX resolves_single_active ON resolves((1)) WHERE status IN ('queued','running','waiting','pause_requested','paused','cancel_requested');
CREATE TABLE commands (resolve_id TEXT NOT NULL REFERENCES resolves(id) ON DELETE CASCADE, node_id TEXT NOT NULL, action TEXT NOT NULL CHECK(action IN ('resolve','remove')), status TEXT NOT NULL DEFAULT 'queued', payload_json TEXT NOT NULL CHECK(json_valid(payload_json)), result_json TEXT CHECK(result_json IS NULL OR json_valid(result_json)), error_json TEXT CHECK(error_json IS NULL OR json_valid(error_json)), progress REAL NOT NULL DEFAULT 0 CHECK(progress>=0 AND progress<=1), checkpoint_json TEXT CHECK(checkpoint_json IS NULL OR json_valid(checkpoint_json)), attempt INTEGER NOT NULL DEFAULT 0 CHECK(attempt>=0), max_attempts INTEGER NOT NULL DEFAULT 1 CHECK(max_attempts>0), timeout_seconds REAL, lease_owner TEXT, lease_expires_at TEXT, created_at TEXT NOT NULL DEFAULT(strftime('%Y-%m-%dT%H:%M:%fZ','now')), started_at TEXT, updated_at TEXT NOT NULL DEFAULT(strftime('%Y-%m-%dT%H:%M:%fZ','now')), completed_at TEXT, PRIMARY KEY(resolve_id,node_id)) STRICT;
CREATE TABLE command_dependencies (resolve_id TEXT NOT NULL, command_id TEXT NOT NULL, depends_on_command_id TEXT NOT NULL, PRIMARY KEY(resolve_id,command_id,depends_on_command_id), CHECK(command_id<>depends_on_command_id), FOREIGN KEY(resolve_id,command_id) REFERENCES commands(resolve_id,node_id) ON DELETE CASCADE, FOREIGN KEY(resolve_id,depends_on_command_id) REFERENCES commands(resolve_id,node_id) ON DELETE CASCADE) STRICT;
"""

_NODE_SELECT = """
SELECT
    n.id,
    n.node_type,
    n.node_class,
    n.config_json,
    s.status,
    s.output_json,
    s.output_type,
    s.error,
    n.permissions,
    n.tags_json,
    n.default_property,
    n.producer_node_id
FROM nodes AS n
JOIN node_state AS s ON s.node_id = n.id
"""


def _json_dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _json_loads(value: Optional[str], default: Any) -> Any:
    if value is None or value == "":
        return default
    return json.loads(value)


class SQLiteGraphStore(GraphStore):
    """Atomic SQLite-backed graph store and future execution ledger."""

    def __init__(self, db_path: str):
        self.db_path = str(Path(db_path))
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._transaction_depth = 0
        self._closed = False
        self._ownership_path = f"{self.db_path}.lock"
        self._ownership_file = open(self._ownership_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(
                self._ownership_file.fileno(),
                fcntl.LOCK_EX | fcntl.LOCK_NB,
            )
        except BlockingIOError as error:
            self._ownership_file.close()
            raise RuntimeError(
                f"graph store is already owned by another agent: {self.db_path}"
            ) from error
        self._ownership_file.seek(0)
        self._ownership_file.truncate()
        self._ownership_file.write(f"{os.getpid()}\n")
        self._ownership_file.flush()

        try:
            self._conn = sqlite3.connect(
                self.db_path,
                isolation_level=None,
                check_same_thread=False,
                timeout=5.0,
            )
            self._conn.row_factory = sqlite3.Row
            self._configure_connection()
            self._initialize_schema()
        except BaseException:
            self._release_ownership()
            raise

    def _configure_connection(self) -> None:
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("graph store is closed")

    @contextmanager
    def transaction(self) -> Iterator[GraphStore]:
        """Serialize and atomically commit one graph/runtime transition."""
        with self._lock:
            self._ensure_open()
            if self._transaction_depth:
                # Store-level operations may establish a complete local
                # transaction while a handler already owns the outer one.
                # Joining keeps the outer transition as the sole commit point.
                yield self
                return
            self._conn.execute("BEGIN IMMEDIATE")
            self._transaction_depth = 1
            try:
                yield self
            except BaseException:
                self._conn.rollback()
                raise
            else:
                self._conn.commit()
            finally:
                self._transaction_depth = 0

    @contextmanager
    def _write_scope(self) -> Iterator[None]:
        """Join an outer transaction or create a complete local mutation."""
        with self._lock:
            self._ensure_open()
            if self._transaction_depth:
                yield
                return
            self._conn.execute("BEGIN IMMEDIATE")
            self._transaction_depth = 1
            try:
                yield
            except BaseException:
                self._conn.rollback()
                raise
            else:
                self._conn.commit()
            finally:
                self._transaction_depth = 0

    def _initialize_schema(self) -> None:
        with self.transaction():
            existing = self._conn.execute(
                """SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                LIMIT 1"""
            ).fetchone()
            if existing is None:
                self._execute_script(_SCHEMA)
                self._conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                logger.info("Initialized SQLite graph schema")

    def _execute_script(self, script: str) -> None:
        statement = ""
        for line in script.splitlines(keepends=True):
            statement += line
            if not sqlite3.complete_statement(statement):
                continue
            sql = statement.strip()
            statement = ""
            if sql:
                self._conn.execute(sql)
        if statement.strip():
            raise RuntimeError("incomplete SQLite schema statement")

    @property
    def schema_version(self) -> int:
        with self._lock:
            self._ensure_open()
            row = self._conn.execute("PRAGMA user_version").fetchone()
            return int(row[0])

    def get_agent_metadata(self, key: str, default: Any = None) -> Any:
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(
                "SELECT value_json FROM agent_metadata WHERE key = ?", (key,)
            ).fetchone()
            return _json_loads(row[0], default) if row is not None else default

    def set_agent_metadata(self, key: str, value: Any) -> None:
        with self._write_scope():
            self._conn.execute(
                """
                INSERT INTO agent_metadata(key, value_json)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                """,
                (key, _json_dumps(value)),
            )

    @staticmethod
    def _row_to_stored(row: sqlite3.Row) -> StoredNode:
        tags = _json_loads(row["tags_json"], [])
        return StoredNode(
            id=row["id"],
            node_type=row["node_type"],
            node_class=row["node_class"],
            config=_json_loads(row["config_json"], {}),
            status=row["status"],
            output=_json_loads(row["output_json"], None),
            output_type=row["output_type"],
            error=row["error"],
            perms=row["permissions"],
            tags=list(tags) if isinstance(tags, list) else [],
            producer_id=row["producer_node_id"],
            default_property=row["default_property"],
        )

    def add_node(self, node: StoredNode) -> None:
        with self._write_scope():
            self._conn.execute(
                """
                INSERT INTO nodes(
                    id, node_type, node_class, config_json, permissions, tags_json,
                    default_property, producer_node_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    node.id,
                    node.node_type,
                    node.node_class,
                    _json_dumps(node.config),
                    node.perms,
                    _json_dumps(list(node.tags)),
                    node.default_property,
                    node.producer_id,
                ),
            )
            self._conn.execute(
                """
                INSERT INTO node_state(
                    node_id, status, output_json, output_type, error
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    node.id,
                    node.status,
                    _json_dumps(node.output) if node.output is not None else None,
                    node.output_type,
                    node.error,
                ),
            )
        logger.debug("Stored node: %s (%s)", node.id, node.node_type)

    def replace_node_definition(
        self,
        node: StoredNode,
        parents: List[str],
    ) -> None:
        with self._write_scope():
            cursor = self._conn.execute(
                """
                UPDATE nodes
                SET node_type = ?, node_class = ?, config_json = ?,
                    permissions = ?, tags_json = ?, default_property = ?,
                    producer_node_id = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ?
                """,
                (
                    node.node_type,
                    node.node_class,
                    _json_dumps(node.config),
                    node.perms,
                    _json_dumps(list(node.tags)),
                    node.default_property,
                    node.producer_id,
                    node.id,
                ),
            )
            self._require_updated(cursor, node.id)
            self._conn.execute("DELETE FROM edges WHERE child_id = ?", (node.id,))
            for position, parent_id in enumerate(parents):
                self._conn.execute(
                    """
                    INSERT INTO edges(parent_id, child_id, position)
                    VALUES (?, ?, ?)
                    """,
                    (parent_id, node.id, position),
                )
            self._conn.execute(
                """
                UPDATE node_state
                SET status = 'pending', output_type = NULL,
                    output_json = NULL, error = NULL,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE node_id = ?
                """,
                (node.id,),
            )
        logger.debug("Replaced generated node definition: %s", node.id)

    def has_node(self, node_id: str) -> bool:
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(
                "SELECT 1 FROM nodes WHERE id = ?", (node_id,)
            ).fetchone()
            return row is not None

    def add_edge(self, parent_id: str, child_id: str) -> None:
        with self._write_scope():
            row = self._conn.execute(
                "SELECT COALESCE(MAX(position) + 1, 0) FROM edges WHERE child_id = ?",
                (child_id,),
            ).fetchone()
            position = int(row[0])
            self._conn.execute(
                "INSERT INTO edges(parent_id, child_id, position) VALUES (?, ?, ?)",
                (parent_id, child_id, position),
            )
        logger.debug("Stored edge: %s -> %s", parent_id, child_id)

    def remove_edge(self, parent_id: str, child_id: str) -> None:
        with self._write_scope():
            cursor = self._conn.execute(
                "DELETE FROM edges WHERE parent_id = ? AND child_id = ?",
                (parent_id, child_id),
            )
            if cursor.rowcount:
                logger.debug("Removed edge: %s -> %s", parent_id, child_id)

    def get_node(self, node_id: str) -> Optional[StoredNode]:
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(
                _NODE_SELECT + " WHERE n.id = ?", (node_id,)
            ).fetchone()
            return self._row_to_stored(row) if row is not None else None

    def get_all_nodes(self) -> List[StoredNode]:
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(_NODE_SELECT + " ORDER BY n.id").fetchall()
            return [self._row_to_stored(row) for row in rows]

    def get_parents(self, node_id: str) -> List[str]:
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(
                """
                SELECT parent_id FROM edges
                WHERE child_id = ?
                ORDER BY position, parent_id
                """,
                (node_id,),
            ).fetchall()
            return [str(row[0]) for row in rows]

    def get_children(self, node_id: str) -> List[str]:
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(
                """
                SELECT child_id FROM edges
                WHERE parent_id = ?
                ORDER BY child_id
                """,
                (node_id,),
            ).fetchall()
            return [str(row[0]) for row in rows]

    def get_roots(self) -> List[str]:
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute("""
                SELECT n.id
                FROM nodes AS n
                WHERE NOT EXISTS (
                    SELECT 1 FROM edges AS e WHERE e.child_id = n.id
                )
                ORDER BY n.id
            """).fetchall()
            return [str(row[0]) for row in rows]

    def update_status(
        self,
        node_id: str,
        status: str,
        output: Optional[Dict[str, Any]] = None,
        output_type: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        with self._write_scope():
            cursor = self._conn.execute(
                """
                UPDATE node_state
                SET status = ?, output_json = ?, output_type = ?, error = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE node_id = ?
                """,
                (
                    status,
                    _json_dumps(output) if output is not None else None,
                    output_type,
                    error,
                    node_id,
                ),
            )
            self._require_updated(cursor, node_id)

    def invalidate_descendants(self, node_id: str) -> int:
        with self._write_scope():
            rows = self._conn.execute("""
                WITH RECURSIVE descendants(id) AS (
                    SELECT child_id FROM edges WHERE parent_id = ?
                    UNION SELECT e.child_id FROM edges e
                    JOIN descendants d ON e.parent_id = d.id
                ) SELECT id FROM descendants ORDER BY id
            """, (node_id,)).fetchall()
            ids = [str(row["id"]) for row in rows]
            self._conn.executemany(
                """UPDATE node_state
                SET status = 'pending', output_type = NULL,
                    output_json = NULL, error = NULL,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE node_id = ?""",
                ((value,) for value in ids),
            )
            return len(ids)

    def set_config(self, node_id: str, config: Dict[str, Any]) -> None:
        with self._write_scope():
            cursor = self._conn.execute(
                """
                UPDATE nodes
                SET config_json = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ?
                """,
                (_json_dumps(config), node_id),
            )
            self._require_updated(cursor, node_id)

    def set_runtime_config(
        self,
        node_id: str,
        config: Dict[str, Any],
    ) -> None:
        with self._write_scope():
            cursor = self._conn.execute(
                """
                UPDATE nodes
                SET config_json = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ?
                """,
                (_json_dumps(config), node_id),
            )
            self._require_updated(cursor, node_id)

    def set_perms(self, node_id: str, perms: str) -> None:
        with self._write_scope():
            cursor = self._conn.execute(
                """
                UPDATE nodes
                SET permissions = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ?
                """,
                (perms, node_id),
            )
            self._require_updated(cursor, node_id)

    def set_tags(self, node_id: str, tags: List[str]) -> None:
        with self._write_scope():
            cursor = self._conn.execute(
                """
                UPDATE nodes
                SET tags_json = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ?
                """,
                (_json_dumps(list(tags)), node_id),
            )
            self._require_updated(cursor, node_id)

    def set_default_property(
        self,
        node_id: str,
        default_property: Optional[str],
    ) -> None:
        with self._write_scope():
            cursor = self._conn.execute(
                """
                UPDATE nodes
                SET default_property = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ?
                """,
                (default_property, node_id),
            )
            self._require_updated(cursor, node_id)

    @staticmethod
    def _require_updated(cursor: sqlite3.Cursor, node_id: str) -> None:
        if cursor.rowcount == 0:
            raise KeyError(f"node not found: {node_id}")

    def remove_node(self, node_id: str) -> bool:
        with self._write_scope():
            cursor = self._conn.execute("DELETE FROM nodes WHERE id = ?", (node_id,))
            if cursor.rowcount:
                return cursor.rowcount > 0

    def clear(self) -> None:
        with self._write_scope():
            self._conn.execute("DELETE FROM command_dependencies")
            self._conn.execute("DELETE FROM commands")
            self._conn.execute("DELETE FROM resolves")
            self._conn.execute(
                """UPDATE applied_graph
                SET snapshot_json = '{"nodes":{}}',
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE singleton = 1"""
            )
            self._conn.execute("DELETE FROM nodes")

    # ---- durable resolve command DAG ----------------------------------------

    def get_applied_graph_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(
                "SELECT snapshot_json FROM applied_graph WHERE singleton = 1"
            ).fetchone()
            return _json_loads(row["snapshot_json"], {"nodes": {}})

    def set_applied_graph_snapshot(self, snapshot: Dict[str, Any]) -> None:
        with self._write_scope():
            self._conn.execute(
                """
                UPDATE applied_graph
                SET snapshot_json = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE singleton = 1
                """,
                (_json_dumps(snapshot),),
            )
            self._conn.execute(
                """UPDATE graph_metadata
                SET applied_revision = desired_revision
                WHERE singleton = 1"""
            )

    def get_graph_revisions(self) -> tuple[int, int]:
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(
                """SELECT desired_revision, applied_revision
                FROM graph_metadata WHERE singleton = 1"""
            ).fetchone()
            return int(row["desired_revision"]), int(row["applied_revision"])

    def create_resolve_plan(
        self,
        resolve_id: str,
        target_revision: int,
        applied_graph: Dict[str, Any],
        desired_graph: Dict[str, Any],
        diff: Dict[str, Any],
        commands: List[Dict[str, Any]],
        dependencies: List[tuple[str, str]],
    ) -> None:
        with self._write_scope():
            self._conn.execute(
                """
                INSERT INTO resolves(
                    id, status, target_revision, applied_graph_json, desired_graph_json,
                    diff_json
                ) VALUES (?, 'queued', ?, ?, ?, ?)
                """,
                (
                    resolve_id,
                    target_revision,
                    _json_dumps(applied_graph),
                    _json_dumps(desired_graph),
                    _json_dumps(diff),
                ),
            )
            self._conn.executemany(
                """
                INSERT INTO commands(
                    resolve_id, node_id, action, payload_json
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    (
                        resolve_id,
                        str(command["node_id"]),
                        str(command["action"]),
                        _json_dumps(command),
                    )
                    for command in commands
                ),
            )
            self._conn.executemany(
                """
                INSERT INTO command_dependencies(
                    resolve_id, command_id, depends_on_command_id
                ) VALUES (?, ?, ?)
                """,
                (
                    (resolve_id, command_id, depends_on)
                    for command_id, depends_on in dependencies
                ),
            )

    def get_current_resolve(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(
                """
                SELECT * FROM resolves
                WHERE status IN (
                    'queued', 'running', 'waiting', 'pause_requested',
                    'paused', 'cancel_requested'
                )
                ORDER BY created_at DESC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            value = dict(row)
            for key in (
                "applied_graph_json",
                "desired_graph_json",
                "diff_json",
                "error_json",
            ):
                value[key.removesuffix("_json")] = _json_loads(
                    value.pop(key),
                    None,
                )
            return value

    def list_resolve_commands(self, resolve_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(
                """
                SELECT * FROM commands
                WHERE resolve_id = ?
                ORDER BY node_id
                """,
                (resolve_id,),
            ).fetchall()
            values = []
            for row in rows:
                value = dict(row)
                for key in (
                    "payload_json",
                    "result_json",
                    "error_json",
                    "checkpoint_json",
                ):
                    value[key.removesuffix("_json")] = _json_loads(
                        value.pop(key),
                        None,
                    )
                values.append(value)
            return values

    def list_command_dependencies(
        self,
        resolve_id: str,
    ) -> List[tuple[str, str]]:
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(
                """
                SELECT command_id, depends_on_command_id
                FROM command_dependencies
                WHERE resolve_id = ?
                ORDER BY command_id, depends_on_command_id
                """,
                (resolve_id,),
            ).fetchall()
            return [
                (str(row["command_id"]), str(row["depends_on_command_id"]))
                for row in rows
            ]

    @staticmethod
    def _resolve_row(row: sqlite3.Row | None) -> Optional[Dict[str, Any]]:
        if row is None:
            return None
        value = dict(row)
        for key in (
            "applied_graph_json",
            "desired_graph_json",
            "diff_json",
            "error_json",
        ):
            value[key.removesuffix("_json")] = _json_loads(
                value.pop(key),
                None,
            )
        return value

    def get_resolve(self, resolve_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(
                "SELECT * FROM resolves WHERE id = ?",
                (resolve_id,),
            ).fetchone()
            return self._resolve_row(row)

    def get_latest_resolve(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(
                "SELECT * FROM resolves ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            return self._resolve_row(row)

    def refresh_resolve_plan(
        self,
        resolve_id: str,
        target_revision: int,
        desired_graph: Dict[str, Any],
        diff: Dict[str, Any],
        commands: List[Dict[str, Any]],
        dependencies: List[tuple[str, str]],
    ) -> bool:
        """Transactionally reconcile the active command set to ``commands``.

        * New commands are added; a command whose intent is unchanged keeps
          its progress (e.g. ``waiting`` for a reboot); a changed intent is
          re-queued.
        * Commands that never ran (``queued``/``blocked``/``cancelled``) and
          are no longer planned are deleted with their dependencies.
        * Executed commands absent from the plan stay as history: the
          caller compiled against the effective applied graph, so any
          compensating removal is itself a planned command.
        * A ``running`` command is never rewritten under the worker: the
          refresh is reported as deferred (target revision not advanced).
        """
        planned = {str(command["node_id"]): command for command in commands}
        deferred = False
        with self._write_scope():
            existing = {
                str(row["node_id"]): row
                for row in self._conn.execute(
                    "SELECT node_id, status, payload_json FROM commands "
                    "WHERE resolve_id = ?",
                    (resolve_id,),
                ).fetchall()
            }
            for node_id, row in existing.items():
                status = str(row["status"])
                old_intent = (_json_loads(row["payload_json"], {}) or {}).get(
                    "intent")
                new = planned.get(node_id)
                if status == "running":
                    if new is None or new.get("intent") != old_intent:
                        deferred = True
                    planned.pop(node_id, None)
                    continue
                if new is None and status in {"queued", "blocked", "cancelled"}:
                    self._conn.execute(
                        "DELETE FROM commands WHERE resolve_id = ? AND "
                        "node_id = ?",
                        (resolve_id, node_id),
                    )
            for command in planned.values():
                self._conn.execute(
                    """
                    INSERT INTO commands(resolve_id, node_id, action, payload_json)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(resolve_id, node_id) DO UPDATE SET
                        action = excluded.action,
                        payload_json = excluded.payload_json,
                        status = CASE
                            WHEN json_extract(commands.payload_json, '$.intent')
                                IS NOT json_extract(excluded.payload_json, '$.intent')
                            THEN 'queued' ELSE commands.status END,
                        result_json = CASE
                            WHEN json_extract(commands.payload_json, '$.intent')
                                IS NOT json_extract(excluded.payload_json, '$.intent')
                            THEN NULL ELSE commands.result_json END,
                        error_json = CASE
                            WHEN json_extract(commands.payload_json, '$.intent')
                                IS NOT json_extract(excluded.payload_json, '$.intent')
                            THEN NULL ELSE commands.error_json END,
                        updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    """,
                    (
                        resolve_id,
                        str(command["node_id"]),
                        str(command["action"]),
                        _json_dumps(command),
                    ),
                )
            remaining = {
                str(row["node_id"]) for row in self._conn.execute(
                    "SELECT node_id FROM commands WHERE resolve_id = ?",
                    (resolve_id,),
                ).fetchall()
            }
            self._conn.execute(
                "DELETE FROM command_dependencies WHERE resolve_id = ?",
                (resolve_id,),
            )
            self._conn.executemany(
                """
                INSERT INTO command_dependencies(
                    resolve_id, command_id, depends_on_command_id
                ) VALUES (?, ?, ?)
                """,
                (
                    (resolve_id, command_id, depends_on)
                    for command_id, depends_on in dependencies
                    if command_id in remaining and depends_on in remaining
                ),
            )
            self._conn.execute(
                """
                UPDATE resolves
                SET target_revision = CASE WHEN ? THEN target_revision ELSE ? END,
                    desired_graph_json = ?, diff_json = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ?
                """,
                (int(deferred), target_revision, _json_dumps(desired_graph),
                 _json_dumps(diff), resolve_id),
            )
        return not deferred

    def update_resolve_status(
        self,
        resolve_id: str,
        status: str,
        error: Optional[Dict[str, Any]] = None,
    ) -> None:
        terminal = status in {"succeeded", "failed", "cancelled"}
        with self._write_scope():
            cursor = self._conn.execute(
                """
                UPDATE resolves
                SET status = ?, error_json = ?,
                    started_at = CASE
                        WHEN ? = 'running' THEN COALESCE(started_at, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                        ELSE started_at
                    END,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                    completed_at = CASE
                        WHEN ? THEN strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                        ELSE NULL
                    END
                WHERE id = ?
                """,
                (status, _json_dumps(error) if error is not None else None,
                 status, terminal, resolve_id),
            )
            if cursor.rowcount == 0:
                raise KeyError(f"resolve not found: {resolve_id}")

    def update_command_status(
        self,
        resolve_id: str,
        node_id: str,
        status: str,
        *,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[Dict[str, Any]] = None,
        progress: Optional[float] = None,
    ) -> None:
        with self._write_scope():
            cursor = self._conn.execute(
                """
                UPDATE commands
                SET status = ?,
                    result_json = ?,
                    error_json = ?,
                    progress = COALESCE(?, progress),
                    attempt = attempt + CASE WHEN ? = 'running' THEN 1 ELSE 0 END,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE resolve_id = ? AND node_id = ?
                """,
                (
                    status,
                    _json_dumps(result) if result is not None else None,
                    _json_dumps(error) if error is not None else None,
                    progress,
                    status,
                    resolve_id,
                    node_id,
                ),
            )
            if cursor.rowcount == 0:
                raise KeyError(f"command not found: {resolve_id}/{node_id}")
            if status == "running":
                self._conn.execute(
                    """
                    UPDATE commands
                    SET started_at = COALESCE(
                        started_at,
                        strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    )
                    WHERE resolve_id = ? AND node_id = ?
                    """,
                    (resolve_id, node_id),
                )
            elif status in {"succeeded", "failed", "cancelled", "skipped"}:
                self._conn.execute(
                    """
                    UPDATE commands
                    SET completed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    WHERE resolve_id = ? AND node_id = ?
                    """,
                    (resolve_id, node_id),
                )

    def recover_active_resolve(
        self, refresh: Sequence[str] = (),
    ) -> Optional[str]:
        with self._write_scope():
            row = self._conn.execute(
                """
                SELECT id FROM resolves
                WHERE status IN (
                    'queued', 'running', 'waiting', 'pause_requested',
                    'paused', 'cancel_requested'
                )
                ORDER BY created_at DESC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            resolve_id = str(row["id"])
            # Interrupted (running) and reboot-blocked (waiting) commands are
            # incomplete; re-queue them so their idempotent operation reruns.
            self._conn.execute(
                """
                UPDATE commands
                SET status = 'queued',
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE resolve_id = ? AND status IN ('running', 'waiting')
                """,
                (resolve_id,),
            )
            # A completed resolve of a refresh node recorded live state from
            # before the restart; observe it again.
            for node_id in refresh:
                self._conn.execute(
                    """
                    UPDATE commands
                    SET status = 'queued',
                        updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    WHERE resolve_id = ? AND node_id = ? AND action = 'resolve'
                      AND status IN ('succeeded', 'skipped')
                    """,
                    (resolve_id, node_id),
                )
            self._conn.execute(
                """
                UPDATE resolves
                SET status = CASE
                        WHEN status = 'cancel_requested' THEN 'cancel_requested'
                        WHEN status IN ('paused', 'pause_requested') THEN 'paused'
                        ELSE 'queued'
                    END,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ?
                """,
                (resolve_id,),
            )
            return resolve_id

    def backup_to(self, destination: str) -> None:
        target = Path(destination)
        if target.resolve() == Path(self.db_path).resolve():
            raise ValueError("backup destination must differ from the live database")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target.unlink()
        with self._lock:
            self._ensure_open()
            backup = sqlite3.connect(str(target))
            try:
                self._conn.backup(backup)
            finally:
                backup.close()

    def _release_ownership(self) -> None:
        ownership_file = getattr(self, "_ownership_file", None)
        if ownership_file is None or ownership_file.closed:
            return
        fcntl.flock(ownership_file.fileno(), fcntl.LOCK_UN)
        ownership_file.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            if self._transaction_depth:
                raise RuntimeError("cannot close graph store during a transaction")
            self._conn.close()
            self._release_ownership()
            self._closed = True
