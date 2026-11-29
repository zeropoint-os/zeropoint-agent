import type { FunctionComponent } from 'preact';
import type { NodeTypeSchema } from '../nodeSchemas';

export interface NodeCreatorProps {
    parentId: string;
    schema: NodeTypeSchema;
    onCancel: () => void;
    onCreated: (newNodeId: string | null) => void;
}

export type NodeCreator = FunctionComponent<NodeCreatorProps>;

type NodeTypeClass = (
    abstract new (...args: any[]) => unknown
) & {
    readonly type: string;
};

const creators = new Map<string, NodeCreator>();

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
