import { useState, useEffect } from 'preact/hooks';
import {
    deleteNodes,
    getMetadata,
    startResolve,
    updateNode,
} from '@zeropoint/api-client';
import type { NodeUpdateRequest } from '@zeropoint/api-client';
import type { DagNode, DagEdge } from './types';
import type { NodeTypeSchema } from './nodeSchemas';
import { PropertyInspector } from './PropertyInspector';
import { TypePicker } from './TypePicker';
import { VarPicker } from './VarPicker';
import { displayName } from './Tile';

interface Props {
    node: DagNode;
    allNodes: DagNode[];
    edges: DagEdge[];
    onNavigate: (id: string) => void;
    schema?: NodeTypeSchema;
    /** All schemas keyed by short picker name. */
    pickerSchemas: Record<string, NodeTypeSchema>;
    /** Called after a server-side change (save/delete/resolve) to refresh. */
    onChanged?: () => void;
}

export function NodeDetail({
    node, allNodes, edges, onNavigate, schema, pickerSchemas, onChanged,
}: Props) {
    const [machineName, setMachineName] = useState('');
    const nodeMap = new Map(allNodes.map(n => [n.id, n]));
    const graphChildrenOf = (id: string) => edges
        .filter(e => e.source === id)
        .map(e => nodeMap.get(e.target))
        .filter(Boolean) as DagNode[];

    const lastSlash = node.id.lastIndexOf('/');
    const parentPath = lastSlash >= 0 ? node.id.slice(0, lastSlash) : '';

    const effPerms = node.effective_perms || '';
    const creatableChildTypes = (
        node.config as Record<string, unknown>
    ).creatable_child_types;
    const hasCreatableChildTypes = (
        creatableChildTypes === null
        || creatableChildTypes === undefined
        || (
            Array.isArray(creatableChildTypes)
            && creatableChildTypes.length > 0
        )
    );
    const canAddChildren = (
        node.type === 'Namespace'
        && effPerms.includes('w')
        && hasCreatableChildTypes
    );
    const canEdit = effPerms.includes('w');
    const canDelete = effPerms.includes('d');

    // --- Edit-mode state ---------------------------------------------
    // `draft` holds the in-flight values; seeded from node.config + node.perms
    // when entering edit mode and discarded on cancel.
    const [editing, setEditing] = useState(false);
    const [draft, setDraft] = useState<Record<string, any>>({});
    const [busy, setBusy] = useState<null | 'save' | 'resolve' | 'delete'>(null);
    const [opError, setOpError] = useState<string | null>(null);

    // Reset edit state whenever we switch nodes.
    useEffect(() => {
        setEditing(false);
        setDraft({});
        setBusy(null);
        setOpError(null);
    }, [node.id]);

    useEffect(() => {
        getMetadata()
            .then(result => setMachineName(String(result.data?.name || '').replace(/\.local$/i, '')))
            .catch(() => setMachineName(''));
    }, []);

    const startEdit = () => {
        setEditing(true);
        setOpError(null);
        setDraft({ ...(node.config || {}), perms: node.perms ?? '***' });
    };
    const cancelEdit = () => {
        setEditing(false);
        setDraft({});
        setOpError(null);
    };
    const onFieldChange = (name: string, value: any) => {
        setDraft(d => ({ ...d, [name]: value }));
    };

    const onSave = async () => {
        setBusy('save'); setOpError(null);
        const { perms: newPerms, ...newConfig } = draft;
        // Only send fields that actually changed, to keep the wire
        // payload small and avoid no-op resets.
        const currentConfig = node.config as Record<string, unknown>;
        const changedConfig: Record<string, any> = {};
        for (const [k, v] of Object.entries(newConfig)) {
            if (JSON.stringify(currentConfig[k]) !== JSON.stringify(v)) {
                changedConfig[k] = v;
            }
        }
        const body: { config?: Record<string, any>; perms?: string } = {};
        if (Object.keys(changedConfig).length > 0) body.config = changedConfig;
        if (newPerms !== node.perms) body.perms = newPerms;

        if (Object.keys(body).length === 0) {
            // Nothing changed — just exit edit mode.
            setBusy(null);
            setEditing(false);
            return;
        }
        const res = await updateNode({
            path: { node_id: node.id },
            body: { type: schema!.type, ...body } as NodeUpdateRequest,
        });
        setBusy(null);
        if (res.error) { setOpError(res.error.message); return; }
        setEditing(false);
        setDraft({});
        onChanged?.();
    };

    const onResolve = async () => {
        setBusy('resolve'); setOpError(null);
        const res = await startResolve();
        setBusy(null);
        if (res.error) { setOpError(res.error.message); return; }
        onChanged?.();
    };

    const onRemove = async () => {
        if (!window.confirm(`Remove ${node.id}? This cannot be undone.`)) return;
        setBusy('delete'); setOpError(null);
        const res = await deleteNodes({ path: { node_id: node.id } });
        setBusy(null);
        if (res.error) { setOpError(res.error.message); return; }
        onChanged?.();
        // Navigate up to the parent if there is one.
        if (parentPath) onNavigate(parentPath);
    };

    // --- Add-child picker --------------------------------------------
    const [pickerOpen, setPickerOpen] = useState(false);
    const onPickType = (typeName: string) => {
        setPickerOpen(false);
        window.location.hash = `#/_new/${node.id}/${typeName}`;
    };
    const onAddChild = () => {
        const choices = Array.isArray(creatableChildTypes)
            ? creatableChildTypes.map(String)
            : Object.keys(pickerSchemas);
        if (choices.length === 1) {
            onPickType(choices[0]);
            return;
        }
        setPickerOpen(true);
    };

    // --- Var linking picker (only on Var-family nodes) ---------------
    const [varPickerOpen, setVarPickerOpen] = useState(false);

    // Linking is an atomic operation — the link itself IS the user's
    // commit. We exit edit mode after a successful link/unlink so the
    // user doesn't accidentally clobber the change by clicking 'save'
    // with the stale draft (the draft was seeded from node.config
    // before the link cleared it; saving would put the old literal
    // back, leaving the graph in a contradictory linked-but-literal
    // state).
    const onPickLinkTarget = async (targetId: string) => {
        setVarPickerOpen(false);
        setBusy('save'); setOpError(null);
        const parents = node.parents.filter(parentId => {
            const type = nodeMap.get(parentId)?.type ?? '';
            return !['Var', 'NamespacedVar', 'OutputVar', 'DirectoryVar'].includes(type);
        });
        parents.push(targetId);
        const res = await updateNode({
            path: { node_id: node.id },
            body: {
                type: schema!.type,
                config: { value: null },
                parents,
            } as NodeUpdateRequest,
        });
        setBusy(null);
        if (res.error) { setOpError(res.error.message); return; }
        setEditing(false);
        setDraft({});
        onChanged?.();
    };
    const onUnlinkSelf = async () => {
        setBusy('save'); setOpError(null);
        const parents = node.parents.filter(parentId => {
            const type = nodeMap.get(parentId)?.type ?? '';
            return !['Var', 'NamespacedVar', 'OutputVar', 'DirectoryVar'].includes(type);
        });
        const res = await updateNode({
            path: { node_id: node.id },
            body: {
                type: schema!.type,
                config: { value: null },
                parents,
            } as NodeUpdateRequest,
        });
        setBusy(null);
        if (res.error) { setOpError(res.error.message); return; }
        setEditing(false);
        setDraft({});
        onChanged?.();
    };

    // Exposure nodes are ordinary graph children. HTTP exposures retain a
    // direct Open action derived from their resolved output.
    const isExposure = node.type === 'Exposure';
    const exposureService = isExposure
        ? allNodes.find(candidate =>
            candidate.type === 'Service' && node.parents.includes(candidate.id))
        : undefined;
    const exposureProtocol = (
        node.output as Record<string, unknown> | null | undefined
    )?.protocol || (
        exposureService?.output as Record<string, unknown> | null | undefined
    )?.protocol;
    const httpUrl = (isExposure && exposureProtocol === 'http'
                     && node.config?.name && machineName)
        ? `http://${node.config.name}-${machineName}.local/`
        : null;

    // Exclusion set for the var picker: this node + all its descendants
    // (server would reject those anyway; client filtering is for UX).
    const descendantsOf = (id: string): Set<string> => {
        const out = new Set<string>([id]);
        const queue = [id];
        while (queue.length > 0) {
            const cur = queue.shift()!;
            for (const c of graphChildrenOf(cur)) {
                if (!out.has(c.id)) {
                    out.add(c.id);
                    queue.push(c.id);
                }
            }
        }
        return out;
    };

    return (
        <div class="detail">
            <div class="detail-header">
                <div class="detail-name">{displayName(node)}</div>
            </div>
            <div class="detail-type">
                {parentPath && <span style="opacity: 0.6;">{parentPath} · </span>}
                {node.type}
            </div>

            {node.error && (
                <div class="detail-section">
                    <div class="detail-error">{node.error}</div>
                </div>
            )}

            {opError && (
                <div class="detail-section">
                    <div class="detail-error">{opError}</div>
                </div>
            )}

            <PropertyInspector
                node={node}
                schema={schema}
                editable={editing}
                values={editing ? draft : undefined}
                onChange={editing ? onFieldChange : undefined}
                allNodes={allNodes}
                onLink={() => setVarPickerOpen(true)}
                onUnlink={onUnlinkSelf}
                onNavigateTo={onNavigate}
                onAddChild={canAddChildren ? onAddChild : undefined}
                compositionExclude={descendantsOf(node.id)}
            />

            <div class="actions">
                {editing ? (
                    <>
                        <button
                            class="btn primary"
                            onClick={onSave}
                            disabled={busy !== null}
                        >{busy === 'save' ? 'saving…' : 'save'}</button>
                        <button class="btn" onClick={cancelEdit} disabled={busy !== null}>cancel</button>
                    </>
                ) : (
                    <>
                        <button
                            class="btn"
                            onClick={startEdit}
                            disabled={!canEdit || busy !== null}
                            title={canEdit ? '' : `not writable (effective perms: ${effPerms || '***'})`}
                        >edit</button>
                        <button
                            class="btn"
                            onClick={onResolve}
                            disabled={busy !== null}
                        >{busy === 'resolve' ? 'resolving…' : 'resolve'}</button>
                        {httpUrl && (
                            <a
                                class="btn"
                                href={httpUrl}
                                target="_blank"
                                rel="noopener noreferrer"
                                style="text-decoration: none;"
                            >open ↗</a>
                        )}
                        <button
                            class="btn"
                            onClick={onRemove}
                            disabled={!canDelete || busy !== null}
                            style={canDelete ? 'color: var(--status-error); border-color: var(--status-error);' : ''}
                            title={canDelete ? '' : `not deletable (effective perms: ${effPerms || '***'})`}
                        >{busy === 'delete' ? 'removing…' : 'remove'}</button>
                    </>
                )}
            </div>

            {pickerOpen && (
                <TypePicker
                    parentId={node.id}
                    schemas={pickerSchemas}
                    allowedTypes={
                        Array.isArray(creatableChildTypes)
                            ? creatableChildTypes.map(String)
                            : undefined
                    }
                    onClose={() => setPickerOpen(false)}
                    onPick={onPickType}
                />
            )}

            {varPickerOpen && (
                <VarPicker
                    title={`link ${node.id} to…`}
                    nodes={allNodes}
                    exclude={descendantsOf(node.id)}
                    onClose={() => setVarPickerOpen(false)}
                    onPick={onPickLinkTarget}
                />
            )}
        </div>
    );
}
