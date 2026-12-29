/**
 * Projects Resolve progress onto tiles.
 *
 * While a Resolve is active its command states describe each node;
 * otherwise each node's own graph status does. A node's state is added to
 * the node and every ancestor on its ownership path (the node id's `/`
 * prefixes) — never along other dependency links — so a tile summarizes
 * its whole owned subtree. The result is a *set* of categories: no counts,
 * no precedence, no progress.
 */
import { createContext } from 'preact';
import type { ResolveResponse } from '@zeropoint/api-client';
import type { DagNode } from './types';

export type RailState = 'error' | 'waiting' | 'running' | 'queued';
type NodeState = RailState | 'success';

/** Fixed display order for rail segments (not a precedence). */
export const RAIL_ORDER: RailState[] = ['error', 'waiting', 'running', 'queued'];

export const RAIL_LABELS: Record<RailState, string> = {
    error: 'error',
    waiting: 'waiting',
    running: 'running',
    queued: 'queued',
};

const ACTIVE_RESOLVE = new Set([
    'queued', 'running', 'waiting', 'pause_requested', 'paused',
    'cancel_requested',
]);
const PAUSED_RESOLVE = new Set(['pause_requested', 'paused']);

export function isActiveResolve(resolve: ResolveResponse | null): boolean {
    return resolve !== null && ACTIVE_RESOLVE.has(resolve.status);
}

function commandState(status: string, resolveStatus: string): NodeState {
    switch (status) {
        case 'succeeded':
        case 'skipped':
            return 'success';
        case 'failed':
            return 'error';
        case 'waiting':
            return 'waiting';
        case 'running':
            return 'running';
        default:
            // queued / blocked / cancelled: not started. A paused Resolve
            // holds them, which is a wait, not a queue.
            return PAUSED_RESOLVE.has(resolveStatus) ? 'waiting' : 'queued';
    }
}

function nodeState(status: string): NodeState {
    switch (status) {
        case 'success':
        case 'success_skip':
        case 'skipped':
            return 'success';
        case 'error':
            return 'error';
        case 'pending_reboot':
            return 'waiting';
        case 'running':
            return 'running';
        default:
            return 'queued';
    }
}

function ancestry(id: string): string[] {
    const segments = id.split('/');
    return segments.map((_, i) => segments.slice(0, i + 1).join('/'));
}

/** Categories present in each node's owned subtree (itself included). */
export function projectStatuses(
    nodes: DagNode[], resolve: ResolveResponse | null,
): Map<string, Set<NodeState>> {
    const own = new Map<string, NodeState>();
    for (const node of nodes) own.set(node.id, nodeState(String(node.status)));
    if (resolve && isActiveResolve(resolve)) {
        for (const command of resolve.nodes) {
            own.set(command.id, commandState(command.status, resolve.status));
        }
    }
    const subtree = new Map<string, Set<NodeState>>();
    for (const [id, state] of own) {
        for (const owner of ancestry(id)) {
            let states = subtree.get(owner);
            if (!states) subtree.set(owner, states = new Set());
            states.add(state);
        }
    }
    return subtree;
}

/** Rail segments for a tile; empty means everything owned succeeded. */
export function railStates(states: Set<NodeState> | undefined): RailState[] {
    if (!states) return [];
    return RAIL_ORDER.filter(state => states.has(state));
}

export function railLabel(states: RailState[]): string {
    if (states.length === 0) return 'Status: all succeeded';
    return `Status: ${states.map(s => RAIL_LABELS[s]).join(', ')}`;
}

export const ResolveStatusContext =
    createContext<Map<string, Set<NodeState>>>(new Map());
