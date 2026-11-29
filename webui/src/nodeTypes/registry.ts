import type { FunctionComponent } from 'preact';
import type { NodeTypeSchema } from '../nodeSchemas';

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
