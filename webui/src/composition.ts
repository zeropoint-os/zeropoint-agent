export interface LiteralPart {
    literal: string;
}

export interface ReferencePart {
    ref: string;
}

export interface ValueComposition {
    kind: 'composition';
    parts: Array<LiteralPart | ReferencePart>;
}

export function isValueComposition(value: unknown): value is ValueComposition {
    if (!value || typeof value !== 'object') return false;
    const candidate = value as Record<string, unknown>;
    if (candidate.kind !== 'composition' || !Array.isArray(candidate.parts)) {
        return false;
    }
    return candidate.parts.every(part => {
        if (!part || typeof part !== 'object') return false;
        const value = part as Record<string, unknown>;
        return (
            Object.keys(value).length === 1
            && (
                typeof value.literal === 'string'
                || typeof value.ref === 'string'
            )
        );
    });
}
