export interface FieldSchema {
    name: string;
    type: string;
    required?: boolean;
    nullable?: boolean;
    default?: unknown;
    description?: string;
    /** Value the field must have (JSON Schema `const`, e.g. `Literal[True]`). */
    const?: unknown;
    /**
     * Where the value goes in the create request: inside `config` (the
     * default), beside it at the top level for per-type request fields
     * such as a required creation confirmation, or only into the new
     * node's id (`{parent}/{name}`) for types whose config has no `name`.
     */
    location?: 'config' | 'request' | 'id';
}

/** Create-request fields every node type shares; not per-type form fields. */
const ENVELOPE_FIELDS = new Set([
    'id', 'type', 'config', 'parents', 'perms', 'tags', 'default_property',
]);

export interface NodeTypeSchema {
    type: string;
    kind: 'node';
    endpoint: '/api/graph/nodes';
    fields: FieldSchema[];
    class_name?: string;
    default_perms?: string;
    doc?: string;
    /**
     * False when the config has no `name` and the form supplies one only
     * for the id. The type picker lists named types; every type remains
     * creatable through its `_new/<parent>/<type>` route.
     */
    named?: boolean;
}

export async function fetchNodeTypes(): Promise<Record<string, NodeTypeSchema>> {
    const response = await fetch('/openapi.json');
    if (!response.ok) throw new Error(`Failed to load OpenAPI: ${response.status}`);
    const spec = await response.json();
    const schemas = spec.components?.schemas ?? {};
    const body = spec.paths?.['/api/graph/nodes']?.post
        ?.requestBody?.content?.['application/json']?.schema;
    const root = dereference(schemas, body?.$ref) ?? body;
    const union = dereference(schemas, root?.$ref) ?? root;
    const mapping = union?.discriminator?.mapping ?? {};
    const types: Record<string, NodeTypeSchema> = {};
    for (const [type, requestRef] of Object.entries(mapping)) {
        const requestSchema = dereference(schemas, requestRef as string);
        const configSchema = dereference(schemas, requestSchema?.properties?.config?.$ref);
        if (!configSchema) continue;
        const named = 'name' in (configSchema.properties ?? {});
        const idFields: FieldSchema[] = named ? [] : [{
            name: 'name',
            type: 'string',
            required: true,
            description: 'Id of the new node under its parent',
            location: 'id',
        }];
        const required = new Set<string>(configSchema.required ?? []);
        const requestRequired = new Set<string>(requestSchema?.required ?? []);
        const requestFields = Object.entries(requestSchema?.properties ?? {})
            .filter(([name]) => !ENVELOPE_FIELDS.has(name))
            .map(([name, raw]: [string, any]) => ({
                ...toField(name, raw, requestRequired.has(name)),
                location: 'request' as const,
            }));
        types[type] = {
            type,
            kind: 'node',
            endpoint: '/api/graph/nodes',
            class_name: String(requestSchema?.title ?? '').replace(/CreateRequest$/, ''),
            default_perms: '***',
            named,
            fields: [
                ...idFields,
                ...Object.entries(configSchema.properties ?? {}).map(
                    ([name, raw]: [string, any]) => {
                        const field = toField(name, raw, required.has(name));
                        if (name === 'value' && /VarCreateConfig$/.test(configSchema.title ?? '')) {
                            field.type = 'string';
                        }
                        return field;
                    },
                ),
                ...requestFields,
            ],
        };
    }
    return types;
}

function dereference(schemas: Record<string, any>, ref?: string): any {
    return ref ? schemas[ref.split('/').pop() ?? ''] : undefined;
}

function toField(name: string, raw: any, required: boolean): FieldSchema {
    return {
        name,
        type: schemaType(raw),
        required,
        nullable: raw.anyOf?.some((value: any) => value.type === 'null'),
        ...('default' in raw ? { default: raw.default } : {}),
        ...(raw.description ? { description: raw.description } : {}),
        ...('const' in raw ? { const: raw.const } : {}),
        ...(Array.isArray(raw.enum) && raw.enum.length === 1
            ? { const: raw.enum[0] } : {}),
    };
}

/** Fields stored in node config (not request-level or id-only). */
export function isConfigField(field: FieldSchema): boolean {
    return (field.location ?? 'config') === 'config';
}

function schemaType(schema: any): string {
    if (schema?.type) return schema.type;
    if ('const' in (schema ?? {})) return jsonType(schema.const);
    if (Array.isArray(schema?.enum) && schema.enum.length === 1) {
        return jsonType(schema.enum[0]);
    }
    return schema?.anyOf?.find((value: any) => value.type !== 'null')?.type ?? 'any';
}

function jsonType(value: unknown): string {
    if (typeof value === 'boolean') return 'boolean';
    if (typeof value === 'number') return 'number';
    if (typeof value === 'string') return 'string';
    return 'any';
}
