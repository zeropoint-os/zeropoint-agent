/** API types matching the server responses. */

export interface DagNode {
    id: string;
    type: string;
    status: string;
    config: Record<string, any>;
    parents: string[];
    error: string | null;
    output?: Record<string, any>;
    path?: string;              // namespace-derived path
    perms?: string;             // instance-level perms (3 chars, r/w/d/*/-)
    effective_perms?: string;   // resolved across all layers
    tags?: string[];            // creator-assigned tags (see tags-model)
}

export interface DagEdge {
    source: string;
    target: string;
}

export interface DagResponse {
    ok: boolean;
    nodes: DagNode[];
    edges: DagEdge[];
}

export interface HealthResponse {
    status: string;
    timestamp: string;
    mode: string;
    graph: { nodes: number; statuses: Record<string, number> };
}

export interface ResolveResponse {
    ok: boolean;
    accepted?: boolean;
    run_id: string;
    status: string;
    mode: string;
    summary: Record<string, number>;
    nodes: DagNode[];
    interaction_required?: boolean;
}

/** Schema for a single field on a node class. */
export interface FieldSchema {
    name: string;
    type: string;             // "string" | "number" | "bool" | "list" | "dict" | "any" | ...
    required?: boolean;
    nullable?: boolean;
    default?: any;
    description?: string;
}

/** Schema for one creatable thing (node class or meta-operation). */
export interface NodeTypeSchema {
    type: string;             // short picker name
    kind: 'node' | 'operation';
    endpoint: string;
    fields: FieldSchema[];
    class_name?: string;      // only set for kind='node'
    module?: string;
    default_perms?: string;
    doc?: string;
}

export interface NodeTypesResponse {
    ok: boolean;
    types: Record<string, NodeTypeSchema>;  // keyed by short name
}

const BASE = '/api';

export async function fetchDag(): Promise<DagResponse> {
    const r = await fetch(`${BASE}/graph`);
    return r.json();
}

export async function fetchHealth(): Promise<HealthResponse> {
    const r = await fetch(`${BASE}/health`);
    return r.json();
}

const TERMINAL_RUN_STATUSES = new Set([
    'succeeded',
    'failed',
    'cancelled',
    'superseded',
    'requires_interaction',
]);

async function waitForRun(initial: ResolveResponse): Promise<ResolveResponse> {
    let run = initial;
    while (!TERMINAL_RUN_STATUSES.has(run.status)) {
        await new Promise(resolve => setTimeout(resolve, 250));
        const response = await fetch(`${BASE}/graph/runs/${encodeURIComponent(run.run_id)}`);
        if (!response.ok) {
            throw new Error(`Failed to poll graph run: HTTP ${response.status}`);
        }
        run = await response.json();
    }
    return run;
}

async function startResolve(url: string, mode: string): Promise<ResolveResponse> {
    const response = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode }),
    });
    if (!response.ok) {
        throw new Error(`Failed to start graph run: HTTP ${response.status}`);
    }
    return waitForRun(await response.json());
}

export async function resolve(mode: string = 'mock'): Promise<ResolveResponse> {
    return startResolve(`${BASE}/graph/resolve`, mode);
}

export async function fetchNodeTypes(): Promise<NodeTypesResponse> {
    const r = await fetch(`${BASE}/node-types`);
    return r.json();
}

/** Wrap an HTTP response into either { ok: data } or { error: detail }. */
async function asResult<T>(r: Response): Promise<{ ok?: T; error?: string; status: number }> {
    if (r.ok) return { ok: (await r.json()) as T, status: r.status };
    let detail = `HTTP ${r.status}`;
    try {
        const body = await r.json();
        if (body?.detail) detail = String(body.detail);
    } catch { /* ignore */ }
    return { error: detail, status: r.status };
}

/** PUT /api/graph/<id> with optional config and/or perms. */
export async function updateNode(
    id: string,
    body: { config?: Record<string, any>; perms?: string },
) {
    const r = await fetch(`${BASE}/graph/${encodePath(id)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    return asResult<{ ok: boolean; node_id: string; invalidated: number }>(r);
}

/** DELETE /api/graph/<id>. */
export async function deleteNode(id: string) {
    const r = await fetch(`${BASE}/graph/${encodePath(id)}`, { method: 'DELETE' });
    const result = await asResult<ResolveResponse>(r);
    if (result.error || !result.ok) return result;
    try {
        const run = await waitForRun(result.ok);
        if (run.status !== 'succeeded') {
            return { error: `Remove run ${run.status}`, status: 409 };
        }
        return { ok: run, status: 200 };
    } catch (error) {
        return { error: error instanceof Error ? error.message : String(error), status: 500 };
    }
}

/** Resolve a single node (or all if id is empty). */
export async function resolveNode(id: string, mode: string = 'live') {
    const url = id
        ? `${BASE}/graph/resolve/${encodePath(id)}`
        : `${BASE}/graph/resolve`;
    try {
        const run = await startResolve(url, mode);
        if (run.status === 'failed' || run.status === 'cancelled' || run.status === 'superseded') {
            return { error: `Graph run ${run.status}`, status: 409 };
        }
        return { ok: run, status: 200 };
    } catch (error) {
        return { error: error instanceof Error ? error.message : String(error), status: 500 };
    }
}

/** Link a Var to another Var. PUT /api/links/<id> body {target}. */
export async function linkVar(id: string, target: string) {
    const r = await fetch(`${BASE}/links/${encodePath(id)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ target }),
    });
    return asResult<{ ok: boolean; node_id: string; target: string | null }>(r);
}

/** Break a Var's existing link. PUT /api/links/<id> body {target: null}. */
export async function unlinkVar(id: string) {
    const r = await fetch(`${BASE}/links/${encodePath(id)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ target: null }),
    });
    return asResult<{ ok: boolean; node_id: string; target: string | null }>(r);
}

/** Create a LAN-visible Exposure for a Service. POST /api/expose. */
export async function exposeService(service_id: string, opts?: { name?: string; host_port?: number }) {
    const r = await fetch(`${BASE}/expose`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ service_id, ...(opts || {}) }),
    });
    return asResult<{
        ok: boolean; exposure_id: string; name: string; protocol: string;
        host_port: number; service_id: string;
    }>(r);
}

/** Delete every Exposure under `service_id`. POST /api/unexpose. */
export async function unexposeService(service_id: string) {
    const r = await fetch(`${BASE}/unexpose`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ service_id }),
    });
    return asResult<{ ok: boolean; deleted: string[] }>(r);
}

/** Encode an id path, keeping the `/` separators readable. */
function encodePath(id: string): string {
    return id.split('/').map(encodeURIComponent).join('/');
}
