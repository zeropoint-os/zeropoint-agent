/**
 * PropertyInspector — schema-driven, recursive node property display
 * and editor.
 *
 * **Read mode** (`editable` unset): renders schema fields + standard
 * fields (path, perms, output, ...) + leftover config keys, all read-
 * only. Used by the node detail view.
 *
 * **Edit mode** (`editable` set + `values` + `onChange`): renders only
 * schema fields plus the `perms` row, controlled by `values`. Standard
 * runtime/derived fields (path, effective_perms, output, error, parents)
 * are hidden because they're not user-settable. Used by the new-node
 * page and (later) the edit-node flow.
 *
 * **Var linking**: when the inspected node is a Var (any subclass), the
 * `value` row gets link-aware behavior:
 *   - In read mode, if the node has a Var parent (linked mode), the
 *     value is rendered as a clickable navigation link to the target.
 *   - In edit mode, a 🔗 link button next to the literal editor opens
 *     the picker. If already linked, a ⛓️‍💥 unlink button reverts to
 *     literal mode.
 * The caller wires the actual behavior via `onLink` / `onUnlink` /
 * `onNavigateTo` props; the inspector renders the affordance.
 */

import type { DagNode } from './types';
import { isConfigField } from './nodeSchemas';
import type { NodeTypeSchema, FieldSchema } from './nodeSchemas';
import { getWidget } from './widgets/registry';
import { listStandardFields } from './widgets/standard-fields';
// Side-effect imports register the built-in widgets and fields.
import './widgets/builtin';
import { useState } from 'preact/hooks';
import { LinkIcon, UnlinkIcon } from './icons';
import { Tile } from './Tile';
import { VarCompositionEditor } from './VarCompositionEditor';
import { isValueComposition } from './composition';
import { getPropertyEditor } from './nodeTypes/registry';

const VAR_TYPES = new Set(['Var', 'NamespacedVar', 'OutputVar', 'DirectoryVar']);

interface Props {
    /** The node being inspected. Required in read mode; optional in edit mode. */
    node?: DagNode;
    /** Schema for the node's type. Drives widget selection and (in edit mode) the field list. */
    schema?: NodeTypeSchema;
    /** When true, fields are rendered as editable widgets. */
    editable?: boolean;
    /** In edit mode, the current field values (controlled). */
    values?: Record<string, any>;
    /** In edit mode, fired when a field changes. */
    onChange?: (name: string, value: any) => void;

    // --- Var linking (optional; only meaningful when `node` is a Var) ---
    /** All nodes (for resolving the link target's display info). */
    allNodes?: DagNode[];
    /** Called when the user clicks 🔗 link. The caller opens a picker. */
    onLink?: () => void;
    /** Called when the user clicks ⛓️‍💥 unlink. */
    onUnlink?: () => void;
    /** Called when the user clicks a linked value to navigate to its target. */
    onNavigateTo?: (id: string) => void;
    onAddChild?: () => void;
    compositionFields?: ReadonlySet<string>;
    compositionExclude?: Set<string>;
}

interface Row {
    name: string;
    type: string;
    field?: FieldSchema;
    value: any;
    /** Edit-mode setter for this row, if editable. */
    onChange?: (next: any) => void;
}

/** Build rows for read mode: schema + standard fields + leftover config. */
function readRows(node: DagNode, schema?: NodeTypeSchema): Row[] {
    const config = node.config as Record<string, unknown>;
    const seen = new Set<string>();
    const rows: Row[] = [];

    if (schema) {
        for (const f of schema.fields.filter(isConfigField)) {
            seen.add(f.name);
            rows.push({ name: f.name, type: f.type, field: f, value: config[f.name] });
        }
    }
    for (const sf of listStandardFields()) {
        if (seen.has(sf.name)) continue;
        const value = sf.source(node);
        if (value === undefined) continue;
        if (value === null && (sf.name === 'error' || sf.name === 'output')) continue;
        seen.add(sf.name);
        rows.push({ name: sf.name, type: sf.type, value });
    }
    for (const [k, v] of Object.entries(config)) {
        if (seen.has(k)) continue;
        seen.add(k);
        rows.push({ name: k, type: 'any', value: v });
    }
    return rows;
}

/** Build rows for edit mode: schema fields + perms, all editable. */
function editRows(
    schema: NodeTypeSchema | undefined,
    values: Record<string, any>,
    onChange: (name: string, value: any) => void,
    creating: boolean,
): Row[] {
    const rows: Row[] = [];
    if (schema) {
        // Request-level fields (e.g. a creation confirmation) apply only
        // when creating; editing an existing node changes its config.
        const fields = creating
            ? schema.fields
            : schema.fields.filter(isConfigField);
        for (const f of fields) {
            rows.push({
                name: f.name,
                type: f.type,
                field: f,
                value: values[f.name] ?? f.default ?? null,
                onChange: (next) => onChange(f.name, next),
            });
        }
    }
    // perms is special: every node has one, regardless of schema.
    // Only include for node-kind schemas (operations don't take perms).
    if (!schema || schema.kind === 'node') {
        rows.push({
            name: 'perms',
            type: 'perms',
            value: values.perms ?? schema?.default_perms ?? '***',
            onChange: (next) => onChange('perms', next),
        });
    }
    return rows;
}

export function PropertyInspector(props: Props) {
    const { node, schema, editable, values, onChange,
            allNodes, onLink, onUnlink, onNavigateTo, onAddChild,
            compositionFields = new Set(),
            compositionExclude = new Set() } = props;
    let rows: Row[];
    if (editable) {
        if (!values || !onChange) {
            throw new Error('PropertyInspector: editable mode requires values and onChange');
        }
        rows = editRows(schema, values, onChange, !node);
    } else {
        if (!node) {
            throw new Error('PropertyInspector: read mode requires a node');
        }
        rows = readRows(node, schema);
    }

    if (rows.length === 0) return null;

    // Linking context: only active when the inspected node is a Var
    // and the caller wired callbacks. Both read and edit modes can
    // surface link affordances — read shows the linked value as a
    // navigation link; edit shows the link / unlink buttons.
    const linkCtx: LinkContext | undefined = node && VAR_TYPES.has(node.type)
        ? {
            node,
            linkedTargetId: findVarParent(node, allNodes || []),
            allNodes: allNodes || [],
            onLink, onUnlink, onNavigateTo,
        }
        : undefined;
    const relationCtx: RelationshipContext = {
        allNodes: allNodes || [],
        onNavigateTo,
        onAddChild,
    };
    let promotedRow: Row | undefined;
    if (!editable && node?.default_property) {
        const index = rows.findIndex(row => row.name === node.default_property);
        if (index >= 0) {
            [promotedRow] = rows.splice(index, 1);
        }
    }

    return (
        <>
            {promotedRow && (
                <PromotedProperty
                    row={promotedRow}
                    relationCtx={relationCtx}
                    nodeType={schema?.type}
                />
            )}
            {rows.length > 0 && (
                <div class="detail-section">
                    <div class="detail-section-title">properties</div>
                    <FieldList
                        rows={rows}
                        editable={editable}
                        linkCtx={linkCtx}
                        relationCtx={relationCtx}
                        compositionFields={compositionFields}
                        compositionExclude={compositionExclude}
                        nodeType={schema?.type}
                        allNodes={allNodes || []}
                    />
                </div>
            )}
        </>
    );
}

/** Information the inspector needs to render link-aware behavior on `value`. */
interface LinkContext {
    node: DagNode;
    linkedTargetId: string | null;
    allNodes: DagNode[];
    onLink?: () => void;
    onUnlink?: () => void;
    onNavigateTo?: (id: string) => void;
}

interface RelationshipContext {
    allNodes: DagNode[];
    onNavigateTo?: (id: string) => void;
    onAddChild?: () => void;
}

function relationshipNodes(ids: string[], context: RelationshipContext): DagNode[] {
    const byId = new Map(context.allNodes.map(node => [node.id, node]));
    return ids.map(id => byId.get(id)).filter(Boolean) as DagNode[];
}

function RelationshipTiles({ name, ids, context }: {
    name: string;
    ids: string[];
    context: RelationshipContext;
}) {
    const nodes = relationshipNodes(ids, context);
    const canAdd = name === 'children' && !!context.onAddChild;
    if (nodes.length === 0 && !canAdd) return null;
    return (
        <div class="tiles" style="padding: 0;">
            {nodes.map(node => (
                <Tile
                    key={node.id}
                    node={node}
                    onClick={() => context.onNavigateTo?.(node.id)}
                />
            ))}
            {canAdd && (
                <button
                    class="tile tile-add"
                    onClick={context.onAddChild}
                    aria-label="add child"
                >
                    <div class="tile-add-icon">+</div>
                    <div class="tile-add-label">add</div>
                </button>
            )}
        </div>
    );
}

function PromotedProperty({ row, relationCtx, nodeType }: {
    row: Row;
    relationCtx: RelationshipContext;
    nodeType?: string;
}) {
    if (row.type === 'relations') {
        return (
            <div class="detail-section detail-promoted-property">
                <RelationshipTiles
                    name={row.name}
                    ids={Array.isArray(row.value) ? row.value : []}
                    context={relationCtx}
                />
            </div>
        );
    }
    return (
        <div class="detail-section detail-promoted-property">
            <Field
                row={row}
                relationCtx={relationCtx}
                nodeType={nodeType}
            />
        </div>
    );
}

function RelationshipField({ name, ids, context }: {
    name: string;
    ids: string[];
    context: RelationshipContext;
}) {
    const [open, setOpen] = useState(false);
    const nodes = relationshipNodes(ids, context);
    const canAdd = name === 'children' && !!context.onAddChild;
    if (nodes.length === 0 && !canAdd) return null;
    return (
        <div class="detail-field-collapsible">
            <button
                type="button"
                class={`disclosure ${open ? 'open' : ''}`}
                onClick={() => setOpen(value => !value)}
                aria-expanded={open}
            >
                <span class="disclosure-chevron">{open ? '▾' : '▸'}</span>
                <span class="disclosure-name">{name}</span>
            </button>
            {open && (
                <div class="nested-body">
                    <RelationshipTiles name={name} ids={ids} context={context} />
                </div>
            )}
        </div>
    );
}

/** Find a Var-typed relationship of `node`, if any (the link target). */
function findVarParent(node: DagNode, allNodes: DagNode[]): string | null {
    const byId = new Map(allNodes.map(n => [n.id, n]));
    for (const pid of node.links) {
        const parent = byId.get(pid);
        if (parent && VAR_TYPES.has(parent.type)) return pid;
    }
    return null;
}

/** Renders a list of rows; used recursively by ObjectWidget too. */
export function FieldList({
    rows,
    editable,
    linkCtx,
    relationCtx,
    compositionFields,
    compositionExclude,
    nodeType,
    allNodes,
}: {
    rows: Row[];
    editable?: boolean;
    linkCtx?: LinkContext;
    relationCtx?: RelationshipContext;
    compositionFields?: ReadonlySet<string>;
    compositionExclude?: Set<string>;
    nodeType?: string;
    allNodes?: DagNode[];
}) {
    return (
        <>
            {rows.map(row => (
                <Field
                    key={row.name}
                    row={row}
                    editable={editable}
                    linkCtx={linkCtx}
                    relationCtx={relationCtx}
                    compositionFields={compositionFields}
                    compositionExclude={compositionExclude}
                    nodeType={nodeType}
                    allNodes={allNodes}
                />
            ))}
        </>
    );
}

function Field({
    row,
    editable,
    linkCtx,
    relationCtx,
    compositionFields = new Set(),
    compositionExclude = new Set(),
    nodeType,
    allNodes = [],
}: {
    row: Row;
    editable?: boolean;
    linkCtx?: LinkContext;
    relationCtx?: RelationshipContext;
    compositionFields?: ReadonlySet<string>;
    compositionExclude?: Set<string>;
    nodeType?: string;
    allNodes?: DagNode[];
}) {
    const isEditable = editable && !!row.onChange;

    // Linking applies only to the 'value' row when the inspected node
    // is a Var. Pass linkCtx through for that case.
    const isValueRow = !!linkCtx && row.name === 'value';

    if (!isEditable && row.type === 'relations' && relationCtx) {
        return (
            <RelationshipField
                name={row.name}
                ids={Array.isArray(row.value) ? row.value : []}
                context={relationCtx}
            />
        );
    }

    // In read mode, object/list rows render as a single-column
    // collapsible: chevron + name + summary on top, indented body below.
    // This keeps the chevron next to the name (not the value) and gives
    // each nesting level a small consistent indent regardless of depth.
    const isCollapsible = !isEditable
        && !isValueRow
        && (row.type === 'list' || row.type === 'dict' || row.type === 'any')
        && row.value !== null
        && row.value !== undefined
        && typeof row.value === 'object'
        && (Array.isArray(row.value)
            ? row.value.length > 0
            : Object.keys(row.value).length > 0);

    if (isCollapsible) {
        return <CollapsibleField row={row} />;
    }

    const editorType = getPropertyEditor(nodeType, row.name, row.value);
    const W = getWidget(editorType ?? row.type);
    return (
        <div class="detail-field">
            <div class="detail-field-key">
                {row.name}
                {row.field?.required && isEditable && (
                    <span class="detail-field-required" title="required">*</span>
                )}
            </div>
            <div class="detail-field-value">
                {(
                    !editorType
                    && (
                        compositionFields.has(row.name)
                        || isValueComposition(row.value)
                    )
                ) ? (
                    <VarCompositionEditor
                        value={row.value}
                        nodes={allNodes}
                        exclude={compositionExclude}
                        readOnly={!isEditable}
                        onChange={row.onChange}
                    />
                ) : isValueRow && !editorType ? (
                    <ValueWithLinking
                        row={row}
                        isEditable={!!isEditable}
                        linkCtx={linkCtx!}
                        Widget={W}
                    />
                ) : (
                    <W
                        value={row.value}
                        schema={row.field}
                        readOnly={!isEditable}
                        onChange={row.onChange}
                    />
                )}
            </div>
        </div>
    );
}

/** Value cell for a Var's `value` row, with link affordance. */
function ValueWithLinking({ row, isEditable, linkCtx, Widget }: {
    row: Row;
    isEditable: boolean;
    linkCtx: LinkContext;
    Widget: ReturnType<typeof getWidget>;
}) {
    const { node, linkedTargetId, allNodes, onLink, onUnlink, onNavigateTo } = linkCtx;
    const linked = linkedTargetId !== null;

    // Read-mode display:
    //   - If linked, render the resolved value as a clickable navigation
    //     link to the target. Resolved value comes from node.output.value.
    //   - Otherwise, normal widget render.
    if (!isEditable) {
        if (linked) {
            const out = (node.output as any)?.value;
            const display = out === undefined || out === null || out === ''
                ? linkedTargetId
                : String(out);
            return (
                <button
                    class="detail-field-value-link"
                    onClick={() => onNavigateTo?.(linkedTargetId!)}
                    title={`linked to ${linkedTargetId}`}
                    type="button"
                >
                    {display}
                </button>
            );
        }
        return (
            <Widget
                value={row.value}
                schema={row.field}
                readOnly
            />
        );
    }

    // Edit mode:
    //   - Linked → show the target id (read-only) + ⛓️‍💥 unlink button.
    //   - Unlinked → show the editable widget + 🔗 link button.
    return (
        <div class="value-with-link">
            {linked ? (
                <span class="widget-path">{linkedTargetId}</span>
            ) : (
                <Widget
                    value={row.value}
                    schema={row.field}
                    readOnly={false}
                    onChange={row.onChange}
                />
            )}
            {linked ? (
                <button
                    class="icon-btn"
                    onClick={onUnlink}
                    title="unlink"
                    type="button"
                >
                    <UnlinkIcon />
                </button>
            ) : (
                <button
                    class="icon-btn"
                    onClick={onLink}
                    title="link to another var"
                    type="button"
                >
                    <LinkIcon />
                </button>
            )}
        </div>
    );
}

function CollapsibleField({ row }: { row: Row }) {
    const value = row.value;
    const isArr = Array.isArray(value);
    const nestedRows = isArr
        ? rowsFromList(value as any[])
        : rowsFromObject(value as Record<string, any>);

    return <CollapsibleRow name={row.name} rows={nestedRows} />;
}

export function rowsFromObject(obj: Record<string, any>): Row[] {
    return Object.entries(obj).map(([k, v]) => ({
        name: k, type: inferType(v), value: v,
    }));
}

/** Reusable collapsible row: chevron + name, body indented underneath. */
export function CollapsibleRow({
    name, rows,
}: { name: string; rows: Row[] }) {
    const [open, setOpen] = useState(false);
    return (
        <div class="detail-field-collapsible">
            <button
                type="button"
                class={`disclosure ${open ? 'open' : ''}`}
                onClick={() => setOpen(o => !o)}
                aria-expanded={open}
            >
                <span class="disclosure-chevron">{open ? '▾' : '▸'}</span>
                <span class="disclosure-name">{name}</span>
            </button>
            {open && (
                <div class="nested-body">
                    <FieldList rows={rows} />
                </div>
            )}
        </div>
    );
}

export function rowsFromList(arr: any[]): Row[] {
    return arr.map((v, i) => ({
        name: String(i), type: inferType(v), value: v,
    }));
}

function inferType(value: any): string {
    if (value === null || value === undefined) return 'string';
    if (typeof value === 'boolean') return 'bool';
    if (typeof value === 'number') return 'number';
    if (typeof value === 'string') return 'string';
    if (Array.isArray(value)) return 'list';
    if (typeof value === 'object') return 'dict';
    return 'any';
}

export type { Row };
