export interface FieldSchema {
    name: string;
    type: string;
    required?: boolean;
    nullable?: boolean;
    default?: unknown;
    description?: string;
}

export interface NodeTypeSchema {
    type: string;
    kind: 'node';
    endpoint: '/api/graph/nodes';
    fields: FieldSchema[];
    class_name?: string;
    default_perms?: string;
    doc?: string;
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
        if (!configSchema?.properties?.name) continue;
        const required = new Set<string>(configSchema.required ?? []);
        types[type] = {
            type,
            kind: 'node',
            endpoint: '/api/graph/nodes',
            class_name: String(requestSchema?.title ?? '').replace(/CreateRequest$/, ''),
            default_perms: '***',
            fields: Object.entries(configSchema.properties).map(([name, raw]: [string, any]) => ({
                name,
                type: name === 'value' && /VarCreateConfig$/.test(configSchema.title ?? '')
                    ? 'string'
                    : schemaType(raw),
                required: required.has(name),
                nullable: raw.anyOf?.some((value: any) => value.type === 'null'),
                ...('default' in raw ? { default: raw.default } : {}),
                ...(raw.description ? { description: raw.description } : {}),
            })),
        };
    }
    return types;
}

function dereference(schemas: Record<string, any>, ref?: string): any {
    return ref ? schemas[ref.split('/').pop() ?? ''] : undefined;
}

function schemaType(schema: any): string {
    if (schema?.type) return schema.type;
    return schema?.anyOf?.find((value: any) => value.type !== 'null')?.type ?? 'any';
}
