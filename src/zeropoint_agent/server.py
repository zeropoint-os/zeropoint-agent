"""Zeropoint Agent — app factory and startup."""

import asyncio
import os
import platform
import sys
import logging
import logging.handlers
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.openapi.utils import get_openapi
from fastapi.staticfiles import StaticFiles

from zeropoint_agent.agent_discovery import AgentAdvertiser
from zeropoint_agent.catalog import DEFAULT_CATALOG_URL
from zeropoint_agent.dag import DAG
from zeropoint_agent.graph_transaction import graph_transaction
from zeropoint_agent.hardware_monitor import HardwareMonitor
from zeropoint_agent.nodes.system.docker import SystemDocker
from zeropoint_agent.nodes.system.dockernetwork import DockerNetwork
from zeropoint_agent.nodes.system.envoy import SystemEnvoy
from zeropoint_agent.nodes.system.reboot import Reboot
from zeropoint_agent.nodes.config.namespace import Namespace
from zeropoint_agent.nodes.config.var import Var
from zeropoint_agent.nodes.hw.disks import DiskInventory
from zeropoint_agent.nodes.hw.inventory import (
    GpuInventory,
    HardwareInventory,
    NetworkInventory,
    PciInventory,
    SystemInventory,
    UsbInventory,
)
from zeropoint_agent.resolve_engine import (
    NodeRunner,
    ResolveAlreadyActive,
    ResolveEngine,
)
from zeropoint_agent.sqlite_store import SQLiteGraphStore
from zeropoint_agent.identity import agent_version, load_or_create_identity
from zeropoint_agent.handlers import health, dag, query, resolve, mutations, meta
from zeropoint_agent.handlers.api_models import ApiError
from zeropoint_agent.xds.runner import XdsRunner
from zeropoint_agent.xds.rehydrate import republish_applied

PACKAGED_WEBUI_DIST = Path(__file__).resolve().parent / "webui"
# A source checkout's build (src/zeropoint_agent -> <checkout>/webui/dist).
# Located from this package, never the working directory, so an installed
# Agent cannot pick up an unrelated, stale webui/dist.
CHECKOUT_WEBUI_DIST = Path(__file__).resolve().parents[2] / "webui" / "dist"


def _webui_dist() -> Path | None:
    """Locate the WebUI bundle: explicit override, checkout build, then wheel."""
    override = os.environ.get("ZEROPOINT_WEBUI_DIST")
    if override:
        path = Path(override)
        return path if path.is_dir() else None
    for path in (CHECKOUT_WEBUI_DIST, PACKAGED_WEBUI_DIST):
        if (path / "index.html").is_file():
            return path
    return None


class _WebUIFiles(StaticFiles):
    """Static WebUI whose HTML is always revalidated: index.html names the
    current content-hashed bundle, so a cached copy would pin an old one."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers["Cache-Control"] = "no-cache"
        return response


class _ColoredFormatter(logging.Formatter):
    COLORS = {
        "DEBUG": "\033[36m", "INFO": "\033[32m", "WARNING": "\033[33m",
        "ERROR": "\033[31m", "CRITICAL": "\033[35m",
    }
    RESET = "\033[0m"

    def format(self, record):
        color = self.COLORS.get(record.levelname, self.RESET)
        record.levelname = f"{color}{record.levelname}{self.RESET}"
        return super().format(record)


def setup_logging():
    log_dir = Path("logs")
    log_dir.mkdir(exist_ok=True)

    logger = logging.getLogger()
    logger.setLevel(logging.DEBUG)
    for h in logger.handlers[:]:
        logger.removeHandler(h)

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG)
    console.setFormatter(_ColoredFormatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    ))
    logger.addHandler(console)

    fh = logging.handlers.RotatingFileHandler(
        log_dir / "zeropoint-agent.log", maxBytes=10*1024*1024, backupCount=5
    )
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - [%(filename)s:%(lineno)d] - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    ))
    logger.addHandler(fh)
    return logger


def create_app(*, node_runner: NodeRunner | None = None) -> FastAPI:
    """Create and configure the FastAPI application.

    Does NOT configure logging — that's the caller's job (the CLI's
    `serve` does it; in-process callers leave the user's existing
    logging config in place).

    `node_runner` replaces how the Resolve engine invokes node operations.
    Production leaves it unset; tests inject fakes here.
    """
    logger = logging.getLogger(__name__)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await _init()
        try:
            yield
        finally:
            await _shutdown()

    app = FastAPI(
        title="Zeropoint Agent API",
        version=agent_version(),
        lifespan=lifespan,
        responses={
            status: {"model": ApiError}
            for status in (400, 403, 404, 409, 422, 500)
        },
    )
    app.state.api_port = int(os.environ.get("ZEROPOINT_AGENT_PORT", "2370"))

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, error: HTTPException):
        detail = error.detail
        code = {
            400: "invalid_request",
            403: "forbidden",
            404: "not_found",
            409: "conflict",
        }.get(error.status_code, "internal_error")
        return JSONResponse(
            status_code=error.status_code,
            content={
                "code": code,
                "message": detail if isinstance(detail, str) else "Request failed",
                "details": None if isinstance(detail, str) else detail,
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, error: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={
                "code": "validation_error",
                "message": "Request validation failed",
                "details": error.errors(),
            },
        )

    # Register route handlers
    app.include_router(health.router)
    graph_routers = (dag.router, resolve.router, query.router, mutations.router)
    for graph_router in graph_routers:
        app.include_router(graph_router, prefix="/api/graph")
    app.include_router(resolve.reboot_router)
    app.include_router(meta.router)

    error_contracts = {
        ("POST", "/api/graph/nodes"): {400, 403, 409, 422, 500},
        ("GET", "/api/graph/nodes/{node_id}"): {404, 422},
        ("PUT", "/api/graph/nodes/{node_id}"): {400, 403, 404, 422, 500},
        ("DELETE", "/api/graph/nodes/{node_id}"): {403, 404, 422, 500},
        ("GET", "/api/graph/query/{pattern}"): {422},
        ("GET", "/api/graph/health/{pattern}"): {422},
        ("GET", "/api/graph/resolve"): {404},
        ("POST", "/api/graph/resolve"): {409, 500},
        ("POST", "/api/graph/resolve/cancel"): {404},
        ("POST", "/api/graph/resolve/pause"): {404, 409},
        ("POST", "/api/graph/resolve/resume"): {404, 409},
        ("POST", "/api/reboot"): {409},
    }
    operation_ids = {
        ("GET", "/api/graph"): "getGraph",
        ("GET", "/api/graph/health"): "getGraphHealth",
        ("GET", "/api/graph/health/{pattern}"): "getSubgraphHealth",
        ("POST", "/api/graph/nodes"): "createNode",
        ("GET", "/api/graph/nodes/{node_id}"): "getNode",
        ("PUT", "/api/graph/nodes/{node_id}"): "updateNode",
        ("DELETE", "/api/graph/nodes/{node_id}"): "deleteNodes",
        ("GET", "/api/graph/query/{pattern}"): "queryGraph",
        ("GET", "/api/graph/resolve"): "getResolve",
        ("POST", "/api/graph/resolve"): "startResolve",
        ("POST", "/api/graph/resolve/cancel"): "cancelResolve",
        ("POST", "/api/graph/resolve/pause"): "pauseResolve",
        ("POST", "/api/graph/resolve/resume"): "resumeResolve",
        ("GET", "/api/health"): "getHealth",
        ("GET", "/api/meta"): "getMetadata",
        ("POST", "/api/reboot"): "reboot",
    }

    def openapi():
        if app.openapi_schema is not None:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            routes=app.routes,
        )
        error_codes = {"400", "403", "404", "409", "422", "500"}
        for path, methods in schema["paths"].items():
            for method, operation in methods.items():
                operation["operationId"] = operation_ids[(method.upper(), path)]
                allowed = {
                    str(code)
                    for code in error_contracts.get((method.upper(), path), set())
                }
                for code in error_codes - allowed:
                    operation["responses"].pop(code, None)
        app.openapi_schema = schema
        return schema

    app.openapi = openapi

    webui_dist = _webui_dist()
    if webui_dist is not None:
        app.mount(
            "/",
            _WebUIFiles(directory=webui_dist, html=True),
            name="webui",
        )

    async def _init():
        store_path = os.environ.get("ZEROPOINT_ROOT_PATH", ".")
        data_dir = Path(store_path) / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        db_path = str(data_dir / "state.db")
        logger.info("Initializing SQLite graph store at %s", db_path)
        app.state.store = SQLiteGraphStore(db_path)
        app.state.identity = load_or_create_identity(app.state.store)
        # DAG.__init__ rehydrates persisted nodes from the store.
        app.state.dag = DAG(store=app.state.store)
        app.state.dag.machine_name = app.state.identity.name
        if os.environ.get("ZEROPOINT_SEED_ROOTS") == "1":
            with graph_transaction(app.state.dag):
                root_specs = (
                    (
                        "settings",
                        Namespace(
                            name="settings",
                            description="Global configuration and detected system values.",
                            creatable_child_types=["namespace", "var"],
                        ),
                        [],
                        "rw*",
                    ),
                    (
                        "modules",
                        Namespace(
                            name="modules",
                            description="Installed application modules.",
                            creatable_child_types=["module"],
                        ),
                        [],
                        "rw*",
                    ),
                    (
                        "system",
                        Namespace(
                            name="system",
                            description="Agent-managed system services and infrastructure.",
                        ),
                        [],
                        "rw-",
                    ),
                    (
                        "system/reboot",
                        Reboot(),
                        ["system"],
                        "r--",
                    ),
                    (
                        "system/docker",
                        SystemDocker(),
                        ["system"],
                        "r--",
                    ),
                    (
                        "system/zeropoint_network",
                        DockerNetwork(
                            name="zeropoint-network",
                            driver="bridge",
                        ),
                        ["system", "system/docker"],
                        "r--",
                    ),
                    (
                        "system/envoy",
                        SystemEnvoy(
                            xds_port=int(
                                os.environ.get(
                                    "ZEROPOINT_XDS_PORT",
                                    "18000",
                                )
                            ),
                            timeout=float(
                                os.environ.get(
                                    "ZEROPOINT_ENVOY_TIMEOUT",
                                    "3600",
                                )
                            ),
                        ),
                        [
                            "system",
                            "system/docker",
                            "system/zeropoint_network",
                        ],
                        "r--",
                    ),
                    (
                        "hardware",
                        Namespace(
                            name="hardware",
                            description="Detected hardware and storage devices.",
                        ),
                        [],
                        "r*d",
                    ),
                    (
                        "hardware/disks",
                        DiskInventory(),
                        ["hardware"],
                        "r--",
                    ),
                    ("hardware/gpus", GpuInventory(), ["hardware"], "r--"),
                    ("hardware/networks", NetworkInventory(), ["hardware"], "r--"),
                    ("hardware/pcis", PciInventory(), ["hardware"], "r--"),
                    ("hardware/system", SystemInventory(), ["hardware"], "r--"),
                    ("hardware/usbs", UsbInventory(), ["hardware"], "r--"),
                    (
                        "settings/zp_arch",
                        Var(
                            name="zp_arch",
                            value={
                                "x86_64": "amd64",
                                "aarch64": "arm64",
                            }.get(platform.machine(), platform.machine()),
                        ),
                        ["settings"],
                        "r--",
                    ),
                    (
                        "settings/zp_gpu_vendor",
                        Var(name="zp_gpu_vendor", value=""),
                        ["settings"],
                        "r--",
                    ),
                    (
                        "settings/zp_catalog_urls",
                        Var(
                            name="zp_catalog_urls",
                            value=[DEFAULT_CATALOG_URL],
                        ),
                        ["settings"],
                        "rw-",
                    ),
                )
                for node_id, node, parents, perms in root_specs:
                    if node_id not in app.state.dag.nodes:
                        app.state.dag.add(
                            node_id,
                            node,
                            parents=parents,
                            perms=perms,
                            default_property=(
                                "value"
                                if node_id == "settings/zp_catalog_urls"
                                else "children"
                                if node_id in {
                                    "hardware",
                                    "modules",
                                    "settings",
                                    "system",
                                }
                                else None
                            ),
                        )
        event_loop = asyncio.get_running_loop()
        logger.info("Graph store initialized (%d nodes loaded)",
                    len(app.state.dag.nodes))

        app.state.resolve_engine = ResolveEngine(
            app.state.dag,
            app.state.store,
            node_runner,
        )

        # xDS server: SystemEnvoy.resolve ensures the actual container is
        # up and points it at this control plane.
        app.state.xds = None
        xds_port = int(os.environ.get("ZEROPOINT_XDS_PORT", "18000"))
        try:
            runner = XdsRunner(port=xds_port)
            # The xDS cache is in-memory: restore routes owned by applied
            # graph nodes before the first snapshot is pushed to Envoy.
            republish_applied(
                app.state.dag,
                runner.cache,
                app.state.store.get_applied_graph_snapshot(),
            )
            await runner.start()
            runner.attach_to_dag(app.state.dag)
            app.state.xds = runner
        except Exception as e:
            logger.warning("xDS server start failed (continuing without): %s", e)

        app.state.resolve_engine.reconcile_on_startup()

        def _refresh_hardware() -> None:
            hardware_nodes = [
                node_id
                for node_id, entry in app.state.dag.nodes.items()
                if isinstance(entry.node, HardwareInventory)
            ]
            if not hardware_nodes:
                return
            try:
                app.state.resolve_engine.start()
            except ResolveAlreadyActive:
                return

        app.state.hardware_monitor = HardwareMonitor(
            lambda: event_loop.call_soon_threadsafe(_refresh_hardware),
            interval_seconds=float(
                os.environ.get(
                    "ZEROPOINT_HARDWARE_REFRESH_SECONDS",
                    "300",
                )
            ),
        )
        app.state.hardware_monitor.start()

        app.state.advertiser = None
        if os.environ.get("ZEROPOINT_MDNS_ADVERTISE", "1") != "0":
            advertiser = AgentAdvertiser(
                app.state.identity,
                app.state.api_port,
            )
            if await asyncio.to_thread(advertiser.start):
                app.state.advertiser = advertiser

    async def _shutdown():
        monitor = getattr(app.state, "hardware_monitor", None)
        if monitor is not None:
            monitor.stop()
        advertiser = getattr(app.state, "advertiser", None)
        if advertiser is not None:
            await asyncio.to_thread(advertiser.stop)
        runner = getattr(app.state, "xds", None)
        if runner is not None:
            await runner.stop()
        try:
            from zeropoint_agent.mdns import close_registry
            await asyncio.to_thread(close_registry)
        except Exception:
            pass
        # Envoy is left running: it keeps serving its last configuration
        # while the agent restarts, and its restart policy brings it back
        # after a host reboot. Startup reconciliation verifies it either way.
        store = getattr(app.state, "store", None)
        if store is not None:
            store.close()

    return app


# For uvicorn: `uvicorn zeropoint_agent.server:app`
app = create_app()
