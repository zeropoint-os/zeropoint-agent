import type { FunctionComponent } from 'preact';
import type { NodeTypeSchema } from '../nodeSchemas';
import type { DagNode } from '../types';

export interface NodeCreatorProps {
    parentId: string;
    schema: NodeTypeSchema;
    onCancel: () => void;
    onCreated: (newNodeId: string | null) => void;
    allNodes?: import('../types').DagNode[];
}

export type NodeCreator = FunctionComponent<NodeCreatorProps>;

type NodeTypeClass = (
    abstract new (...args: any[]) => unknown
) & {
    readonly type: string;
};

const creators = new Map<string, NodeCreator>();
const composedFields = new Map<string, ReadonlySet<string>>();
const propertyEditors = new Map<
    string,
    Array<{
        property: string;
        editor: string;
        matches: (value: unknown) => boolean;
    }>
>();
const subtitles = new Map<string, (node: DagNode) => string>();

export function creator(component: NodeCreator) {
    return function registerCreator<T extends NodeTypeClass>(
        nodeType: T,
        _context: ClassDecoratorContext<T>,
    ): void {
        creators.set(nodeType.type, component);
    };
}

export function getNodeCreator(type: string): NodeCreator | undefined {
    return creators.get(type);
}

export function compositionFields(...fields: string[]) {
    return function registerCompositionFields<T extends NodeTypeClass>(
        nodeType: T,
        _context: ClassDecoratorContext<T>,
    ): void {
        composedFields.set(nodeType.type, new Set(fields));
    };
}

export function getCompositionFields(type: string): ReadonlySet<string> {
    return composedFields.get(type) ?? new Set();
}

export function propertyEditor(
    property: string,
    editor: string,
    matches: (value: unknown) => boolean = () => true,
) {
    return function registerPropertyEditor<T extends NodeTypeClass>(
        nodeType: T,
        _context: ClassDecoratorContext<T>,
    ): void {
        const registrations = propertyEditors.get(nodeType.type) ?? [];
        registrations.push({ property, editor, matches });
        propertyEditors.set(nodeType.type, registrations);
    };
}

export function getPropertyEditor(
    type: string | undefined,
    property: string,
    value: unknown,
): string | undefined {
    if (!type) return undefined;
    return propertyEditors.get(type)?.find(registration =>
        registration.property === property
        && registration.matches(value)
    )?.editor;
}

export function subtitle(formatter: (node: DagNode) => string) {
    return function registerSubtitle<T extends NodeTypeClass>(
        nodeType: T,
        _context: ClassDecoratorContext<T>,
    ): void {
        subtitles.set(nodeType.type, formatter);
    };
}

export function getNodeSubtitle(node: DagNode): string | undefined {
    const value = subtitles.get(node.type)?.(node).trim();
    return value || undefined;
}
