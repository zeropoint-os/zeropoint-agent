import type { DagNode } from '../types';
import { subtitle } from './registry';

@subtitle(diskSubtitle)
export class DiskNode {
    static get type() {
        return 'Disk';
    }
}

function diskSubtitle(node: DagNode): string {
    const count = node.children.length;
    return `${count} partition${count === 1 ? '' : 's'}`;
}
