import { useContext } from 'preact/hooks';
import type { DagNode } from './types';
import {
    ResolveStatusContext, railLabel, railStates,
} from './resolveStatus';
import { getNodeSubtitle } from './nodeTypes/registry';

interface TileProps {
    node: DagNode;
    onClick: () => void;
}

function tileValue(node: DagNode, title: string): string {
    const c = node.config as Record<string, unknown>;
    if (c.description) return String(c.description);
    if (!node.friendly_name && c.stable_id) return String(c.stable_id);
    if (c.mountpoint) return String(c.mountpoint);
    if (c.path) return String(c.path);
    if (c.interface) return String(c.interface);
    if (c.driver) return `${c.driver} ${c.version || ''}`;
    if (c.module_id) return String(c.module_id);
    if (c.filesystem) return String(c.filesystem);
    if (!node.friendly_name && c.name && String(c.name) !== title) {
        return String(c.name);
    }
    if (c.port) return `:${c.port}`;
    if (c.number && `partition ${c.number}` !== title) return `partition ${c.number}`;
    return '';
}

export function displayName(node: DagNode): string {
    if (node.friendly_name) return node.friendly_name;
    const lastSlash = node.id.lastIndexOf('/');
    return lastSlash >= 0 ? node.id.slice(lastSlash + 1) : node.id;
}

export function Tile({ node, onClick }: TileProps) {
    const title = displayName(node);
    const value = getNodeSubtitle(node) ?? tileValue(node, title);
    const states = railStates(useContext(ResolveStatusContext).get(node.id));
    const label = railLabel(states);

    return (
        <div class="tile" onClick={onClick}>
            <div class="tile-header">
                <div class="tile-name" title={title}>{title}</div>
            </div>
            {value && <div class="tile-value" title={value}>{value}</div>}
            {/* Informational only: one fixed-length segment per state
                present in the owned subtree; never counts or progress. */}
            <div
                class="tile-rail"
                role="img"
                aria-label={label}
                title={label}
                data-states={states.length ? states.join(' ') : 'success'}
            >
                {states.length === 0
                    ? <span class="rail-segment rail-success" />
                    : states.map(state => (
                        <span key={state} class={`rail-segment rail-${state}`} />
                    ))}
            </div>
        </div>
    );
}
