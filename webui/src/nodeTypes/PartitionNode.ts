import type { DagNode } from '../types';
import { formatBytes } from '../formatters';
import { subtitle } from './registry';

@subtitle(partitionSubtitle)
export class PartitionNode {
    static get type() {
        return 'Partition';
    }
}

function partitionSubtitle(node: DagNode): string {
    const output = (node.output ?? {}) as Record<string, unknown>;
    const config = (node.config ?? {}) as Record<string, unknown>;
    const size = positive(output.size)
        ?? (numeric(config.size_mb) ?? 0) * 1024 * 1024;
    const free = numeric(output.free);
    const total = formatBytes(size);
    return free === undefined
        ? total
        : `${total} · ${formatBytes(free)} free`;
}

function numeric(value: unknown): number | undefined {
    return typeof value === 'number' && Number.isFinite(value)
        ? value
        : undefined;
}

function positive(value: unknown): number | undefined {
    const number = numeric(value);
    return number !== undefined && number > 0 ? number : undefined;
}
