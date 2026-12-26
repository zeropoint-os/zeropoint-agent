/**
 * NewNodePage — the form for creating a node under a parent namespace
 * via a type schema. Reuses PropertyInspector in editable mode for the
 * form itself; the page just provides the chrome (header, save/cancel,
 * error display, post-save navigation).
 *
 * Dispatches by `schema.kind`:
 *   - "node":      wraps the form values into {id, type, config, parents, perms}
 *                  and POSTs to /api/graph/nodes (default endpoint for nodes).
 *   - "operation": POSTs the values verbatim to schema.endpoint, then
 *                  navigates to the resulting node if the response
 *                  includes one (e.g. module install).
 *
 * The id of a node-kind creation comes from {parent}/{name} where
 * `name` is read from the form's `name` field. For types whose config
 * has no `name`, the schema adds an id-only `name` field that is not
 * sent in `config`. Request-level schema fields (e.g. a required
 * creation confirmation) are sent beside `config`.
 */

import { useState } from 'preact/hooks';
import { createNode } from '@zeropoint/api-client';
import type { NodeCreateRequest } from '@zeropoint/api-client';
import type { NodeTypeSchema } from './nodeSchemas';
import { PropertyInspector } from './PropertyInspector';
import type { DagNode } from './types';
import { getCompositionFields } from './nodeTypes/registry';

interface Props {
    parentId: string;
    schema: NodeTypeSchema;
    onCancel: () => void;
    onCreated: (newNodeId: string | null) => void;
    allNodes?: DagNode[];
}

export function NewNodePage({
    parentId, schema, onCancel, onCreated, allNodes = [],
}: Props) {
    // Seed values from schema defaults so widgets render something sensible.
    const initial: Record<string, any> = {};
    for (const f of schema.fields) {
        if ('default' in f) initial[f.name] = f.default;
    }
    if (schema.kind === 'node') {
        initial.perms = 'rwd';
    }

    const [values, setValues] = useState<Record<string, any>>(initial);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState<string | null>(null);

    const onChange = (name: string, value: any) => {
        setValues(v => ({ ...v, [name]: value }));
    };

    const validate = (): string | null => {
        for (const f of schema.fields) {
            const v = values[f.name];
            if (f.required && (v === undefined || v === null || v === '')) {
                return f.const === true
                    ? `Check '${f.name}' to continue`
                    : `Required field '${f.name}' is empty`;
            }
            if ('const' in f && v !== undefined && v !== f.const) {
                return f.const === true
                    ? `Check '${f.name}' to continue`
                    : `Field '${f.name}' must be ${JSON.stringify(f.const)}`;
            }
        }
        if (schema.kind === 'node' && !('name' in values)) {
            return `Schema for ${schema.type} has no 'name' field; can't derive an id`;
        }
        // Node names become path segments in the graph id; restrict to a
        // sane identifier alphabet so the URL/router/store all stay happy.
        if (schema.kind === 'node') {
            return validateNodeName(String(values.name ?? ''));
        }
        return null;
    };

    const onSave = async () => {
        const err = validate();
        if (err) { setError(err); return; }
        setBusy(true); setError(null);
        try {
            await createGraphNode(parentId, schema, values, onCreated);
        } catch (e: any) {
            setError(e.message || String(e));
        } finally {
            setBusy(false);
        }
    };

    return (
        <div class="detail">
            <div class="detail-header">
                <div class="detail-name">add {schema.type}</div>
            </div>
            <div class="detail-type">
                <span style="opacity: 0.6;">under {parentId} · </span>
                {schema.kind}
            </div>
            {schema.doc && (
                <div class="detail-section">
                    <div style="color: var(--fg-muted); font-size: 13px;">
                        {schema.doc}
                    </div>
                </div>
            )}

            {error && (
                <div class="detail-section">
                    <div class="detail-error">{error}</div>
                </div>
            )}

            <PropertyInspector
                schema={schema}
                editable
                values={values}
                onChange={onChange}
                allNodes={allNodes}
                compositionFields={getCompositionFields(schema.type)}
            />

            <div class="actions">
                <button
                    class="btn primary"
                    onClick={onSave}
                    disabled={busy}
                >{busy ? 'saving…' : 'save'}</button>
                <button
                    class="btn"
                    onClick={onCancel}
                    disabled={busy}
                >cancel</button>
            </div>
        </div>
    );
}

/** POST /api/graph/nodes with the form wrapped into a NodeSpec. */
export function validateNodeName(name: string): string | null {
    if (!name) return 'Name is required';
    if (!/^[A-Za-z0-9_]+$/.test(name)) {
        return (
            'Name must be a valid identifier (A-Z, a-z, 0-9, _); '
            + `got ${JSON.stringify(name)}`
        );
    }
    return null;
}

export async function createGraphNode(
    parentId: string,
    schema: NodeTypeSchema,
    values: Record<string, any>,
    onCreated: (id: string | null) => void,
) {
    const name = String(values.name);
    const newId = parentId ? `${parentId}/${name}` : name;
    const { perms, ...rest } = values;
    const locations = new Map(schema.fields.map(f => [f.name, f.location]));
    const config: Record<string, any> = {};
    const request: Record<string, any> = {};
    for (const [key, value] of Object.entries(rest)) {
        const location = locations.get(key);
        if (location === 'id') continue;
        (location === 'request' ? request : config)[key] = value;
    }
    const body = {
        ...request,
        id: newId,
        type: schema.type,
        config,
        parents: parentId ? [parentId] : [],
        perms,
    };
    const result = await createNode({ body: body as NodeCreateRequest });
    if (result.error) throw new Error(result.error.message);
    onCreated(newId);
}
