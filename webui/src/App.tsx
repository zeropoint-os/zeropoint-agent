import { useState, useEffect, useMemo, useRef } from 'preact/hooks';
import {
    getGraph, getHealth, getResolve, startResolve,
} from '@zeropoint/api-client';
import type { ResolveResponse } from '@zeropoint/api-client';
import type { DagNode, DagEdge, HealthResponse } from './types';
import type { NodeTypeSchema } from './nodeSchemas';
import { fetchNodeTypes } from './nodeSchemas';
import { NodeDetail } from './NodeDetail';
import { NewNodePage } from './NewNodePage';
import { Tile, displayName } from './Tile';
import { getNodeCreator } from './nodeTypes/registry';
import {
    ResolveStatusContext, isActiveResolve, projectStatuses,
} from './resolveStatus';

/** Resolve polling: prompt while one is active, relaxed otherwise. */
export const ACTIVE_RESOLVE_POLL_MS = 1000;
export const IDLE_RESOLVE_POLL_MS = 5000;

function childrenMap(edges: DagEdge[]): Map<string, string[]> {
    const m = new Map<string, string[]>();
    for (const e of edges) {
        const list = m.get(e.source) || [];
        list.push(e.target);
        m.set(e.source, list);
    }
    return m;
}

function findRoots(nodes: DagNode[], edges: DagEdge[]): string[] {
    const hasParent = new Set(edges.map(e => e.target));
    return nodes.filter(n => !hasParent.has(n.id)).map(n => n.id);
}

function ownershipPath(id: string | null): string[] {
    if (!id) return [];
    const segments = id.split('/');
    return segments.map((_, index) => segments.slice(0, index + 1).join('/'));
}

export function App() {
    const [nodes, setNodes] = useState<DagNode[]>([]);
    const [edges, setEdges] = useState<DagEdge[]>([]);
    const [health, setHealth] = useState<HealthResponse | null>(null);
    const [isDark, setIsDark] = useState(() => {
        const saved = localStorage.getItem('zp-theme');
        if (saved) return saved === 'dark';
        return window.matchMedia('(prefers-color-scheme: dark)').matches;
    });

    // Canonical ownership path derived from the node id. Graph edges can
    // include additional links and therefore are not suitable for breadcrumbs.
    const getHashId = (): string | null => {
        const hash = window.location.hash.replace(/^#\/?/, '');
        return hash || null;
    };

    // Parse a `_new/<parent-id>/<schema-name>` hash. Parent ids can
    // themselves contain slashes (e.g. `modules/echo`); the schema name
    // is always the last segment. Returns null if the hash isn't a
    // new-node route.
    const parseNewRoute = (raw: string | null): { parent: string; type: string } | null => {
        if (!raw || !raw.startsWith('_new/')) return null;
        const rest = raw.slice('_new/'.length);
        const lastSlash = rest.lastIndexOf('/');
        if (lastSlash < 0) return null;
        return {
            parent: rest.slice(0, lastSlash),
            type: rest.slice(lastSlash + 1),
        };
    };

    const [navStack, setNavStack] = useState<string[]>(() => {
        const id = getHashId();
        // _new/... is a transient route — it doesn't go on the nav stack.
        if (parseNewRoute(id) !== null) return [];
        return ownershipPath(id);
    });
    const currentId = navStack.length > 0 ? navStack[navStack.length - 1] : null;
    const [newRoute, setNewRoute] = useState<{ parent: string; type: string } | null>(
        () => parseNewRoute(getHashId())
    );

    // Type schemas, fetched once. Indexed two ways:
    //   - schemasByPickerName: short name → schema (for the type picker)
    //   - schemasByClassName:  class name → schema (for matching DagNode.type)
    const [schemasByPickerName, setSchemasByPickerName] =
        useState<Record<string, NodeTypeSchema>>({});
    const [schemasByClassName, setSchemasByClassName] =
        useState<Record<string, NodeTypeSchema>>({});
    useEffect(() => {
        fetchNodeTypes()
            .then(byPicker => {
                const byClass: Record<string, NodeTypeSchema> = {};
                for (const s of Object.values(byPicker)) {
                    if (s.class_name) byClass[s.class_name] = s;
                }
                setSchemasByPickerName(byPicker);
                setSchemasByClassName(byClass);
            })
            .catch(e => console.error('Failed to load type schemas:', e));
    }, []);

    // Apply theme
    useEffect(() => {
        document.documentElement.classList.toggle('dark', isDark);
        localStorage.setItem('zp-theme', isDark ? 'dark' : 'light');
    }, [isDark]);

    // Sync hash → state on popstate (back/forward, deep link)
    useEffect(() => {
        const onHashChange = () => {
            const id = getHashId();
            const newRouteParsed = parseNewRoute(id);
            setNewRoute(newRouteParsed);
            if (newRouteParsed !== null) {
                // Don't touch the nav stack while on a new-node route;
                // cancelling returns the user to their previous node.
                return;
            }
            setNavStack(ownershipPath(id));
        };
        window.addEventListener('hashchange', onHashChange);
        return () => window.removeEventListener('hashchange', onHashChange);
    }, []);

    // Navigate to a canonical ownership path. Updates hash; the hashchange
    // listener applies the same normalization for back/forward and deep links.
    const navigate = (id: string | null) => {
        setNavStack(() => {
            const next = ownershipPath(id);
            // Keep hash in sync.
            const newHash = next.length > 0 ? `/${next[next.length - 1]}` : '/';
            if (window.location.hash !== `#${newHash}`) {
                window.location.hash = newHash;
            }
            return next;
        });
    };

    const [resolve, setResolve] = useState<ResolveResponse | null>(null);
    const wakeResolvePoll = useRef<() => void>(() => {});

    const loadResolve = async (): Promise<ResolveResponse | null> => {
        const result = await getResolve();
        if (result.error) {
            if (result.response?.status === 404) {
                setResolve(null);
                return null;
            }
            throw result.error;
        }
        const value = result.data ?? null;
        setResolve(value);
        return value;
    };

    const load = async () => {
        // Any change (resolve, edit, delete) may start or extend a Resolve.
        wakeResolvePoll.current();
        await loadGraphOnly();
    };

    const loadGraphOnly = async () => {
        try {
            const [graphResult, healthResult] = await Promise.all([getGraph(), getHealth()]);
            if (graphResult.error) throw graphResult.error;
            if (healthResult.error) throw healthResult.error;
            const dag = graphResult.data;
            const h = healthResult.data;
            if (!dag || !h) throw new Error('API returned no data');
            setNodes(dag.nodes || []);
            setEdges(dag.edges || []);
            setHealth(h);
        } catch (e) {
            console.error('Failed to load DAG:', e);
        }
    };

    useEffect(() => {
        void loadGraphOnly();
        const interval = setInterval(loadGraphOnly, 5000);
        return () => clearInterval(interval);
    }, []);

    useEffect(() => {
        let stopped = false;
        let timer: ReturnType<typeof setTimeout> | undefined;
        let wasActive = false;
        const tick = async () => {
            clearTimeout(timer);
            let active = wasActive;
            try {
                active = isActiveResolve(await loadResolve());
            } catch (e) {
                console.error('Failed to load Resolve:', e);
            }
            if (stopped) return;
            if (wasActive && !active) {
                // Finished: show the graph's settled statuses right away.
                void loadGraphOnly();
            }
            wasActive = active;
            timer = setTimeout(
                tick, active ? ACTIVE_RESOLVE_POLL_MS : IDLE_RESOLVE_POLL_MS);
        };
        wakeResolvePoll.current = () => { void tick(); };
        void tick();
        return () => {
            stopped = true;
            clearTimeout(timer);
            wakeResolvePoll.current = () => {};
        };
    }, []);

    const resolveStatuses = useMemo(
        () => projectStatuses(nodes, resolve), [nodes, resolve]);

    const nodeMap = new Map(nodes.map(n => [n.id, n]));
    const cm = childrenMap(edges);
    const roots = findRoots(nodes, edges);
    const current = currentId ? nodeMap.get(currentId) || null : null;
    const isHome = currentId === null;

    // Pivot path = canonical node ownership path (no graph-edge traversal).
    const pivotPath = navStack;

    // Siblings at current level — children of the previous navigation step
    // (or roots if we're at the top of the stack).
    const previousId = navStack.length >= 2 ? navStack[navStack.length - 2] : null;
    const siblings = previousId ? (cm.get(previousId) || []) : roots;

    const handleResolve = async () => {
        const result = await startResolve();
        if (result.error) throw result.error;
        await load();
    };

    const total = health?.graph?.nodes || 0;
    const statusSummary = health?.graph?.statuses || {};

    // Empty state
    if (nodes.length === 0) {
        return (
            <div class="app">
                <div class="title-bar">
                    <div class="title">zeropoint</div>
                    <button class="theme-toggle" onClick={() => setIsDark(!isDark)}>
                        {isDark ? '☀' : '☾'}
                    </button>
                </div>
                <div class="empty-state">
                    <div class="empty-state-title">no nodes</div>
                </div>
                <div class="status-bar">
                    <span>0 nodes</span>
                </div>
            </div>
        );
    }

    return (
        <ResolveStatusContext.Provider value={resolveStatuses}>
        <div class="app">
            <div class="title-bar">
                <div class="title">zeropoint</div>
                <button class="theme-toggle" onClick={() => setIsDark(!isDark)}>
                    {isDark ? '☀' : '☾'}
                </button>
            </div>
            <div class="subtitle">
                {Object.entries(statusSummary).map(([s, c]) => `${c} ${s.replace('_', ' ')}`).join(' · ')}
            </div>

            {/* Pivot — canonical ownership path plus same-level siblings.
                Additional graph links never become breadcrumb ancestors. */}
            <div class="pivot">
                <button
                    class={`pivot-tab ${isHome ? 'active' : ''}`}
                    onClick={() => navigate(null)}
                >
                    home
                </button>
                {pivotPath.map(id => {
                    const node = nodeMap.get(id);
                    const label = node
                        ? displayName(node)
                        : id;
                    return (
                        <button
                            key={id}
                            class={`pivot-tab ${id === currentId ? 'active' : ''}`}
                            onClick={() => navigate(id)}
                        >
                            {label}
                        </button>
                    );
                })}
                {/* Siblings of the current node, not yet visited. */}
                {!isHome && siblings
                    .filter(id => id !== currentId && !pivotPath.includes(id))
                    .map(id => {
                        const node = nodeMap.get(id);
                        const label = node
                            ? displayName(node)
                            : id;
                        return (
                            <button
                                key={id}
                                class="pivot-tab"
                                onClick={() => navigate(id)}
                            >
                                {label}
                            </button>
                        );
                    })}
            </div>

            <div class="content">
                {/* New-node create page */}
                {newRoute && <NewNodeRouteView
                    route={newRoute}
                    schemas={schemasByPickerName}
                    allNodes={nodes}
                    onLoad={load}
                />}

                {/* Home: live tiles for root nodes */}
                {isHome && !newRoute && (
                    <div class="tiles">
                        {roots.map(rootId => {
                            const node = nodeMap.get(rootId);
                            if (!node) return null;
                            return (
                                <Tile
                                    key={rootId}
                                    node={node}
                                    onClick={() => navigate(rootId)}
                                />
                            );
                        })}
                    </div>
                )}

                {/* Node detail + children tiles */}
                {current && !newRoute && (
                    <NodeDetail
                        node={current}
                        allNodes={nodes}
                        edges={edges}
                        onNavigate={(id) => navigate(id)}
                        schema={schemasByClassName[current.type]}
                        pickerSchemas={schemasByPickerName}
                        onChanged={load}
                    />
                )}
            </div>

            <div class="status-bar">
                <span>{total} nodes</span>
                <button class="btn primary" onClick={handleResolve}>⚡ resolve</button>
            </div>
        </div>
        </ResolveStatusContext.Provider>
    );
}

/** Stable wrapper around NewNodePage so its component identity (and
 * therefore its local state) survives App's polling re-renders.
 * Without this — i.e. when NewNodePage was rendered through an inline
 * IIFE inside App's JSX — every poll appeared to reset the form's
 * inputs because the surrounding rendering context wasn't stable. */
function NewNodeRouteView({ route, schemas, allNodes, onLoad }: {
    route: { parent: string; type: string };
    schemas: Record<string, NodeTypeSchema>;
    allNodes: DagNode[];
    onLoad: () => void;
}) {
    const schema = schemas[route.type];
    if (!schema) {
        return (
            <div class="detail">
                <div class="detail-error">Unknown type: {route.type}</div>
                <div class="actions">
                    <button
                        class="btn"
                        onClick={() => { window.location.hash = `/${route.parent}`; }}
                    >back</button>
                </div>
            </div>
        );
    }
    const Creator = getNodeCreator(schema.type) ?? NewNodePage;
    return (
        <Creator
            parentId={route.parent}
            schema={schema}
            allNodes={allNodes}
            onCancel={() => {
                window.location.hash = route.parent ? `/${route.parent}` : '/';
            }}
            onCreated={(createdId) => {
                onLoad();
                window.location.hash = createdId
                    ? `/${createdId}`
                    : (route.parent ? `/${route.parent}` : '/');
            }}
        />
    );
}
