import { useState } from 'preact/hooks';
import type { NodeCreatorProps } from '../nodeTypes/registry';
import { createGraphNode, validateNodeName } from '../NewNodePage';

export function ModuleCreator({
    parentId, schema, onCancel, onCreated,
}: NodeCreatorProps) {
    const [name, setName] = useState('');
    const [source, setSource] = useState('');
    const [description, setDescription] = useState('');
    const [overrides, setOverrides] = useState('{}');
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState<string | null>(null);

    const onSave = async () => {
        const nameError = validateNodeName(name);
        if (nameError) {
            setError(nameError);
            return;
        }
        if (!source.trim()) {
            setError('Module source is required');
            return;
        }
        let parsedOverrides: Record<string, string>;
        try {
            const parsed = JSON.parse(overrides || '{}');
            if (
                parsed === null
                || Array.isArray(parsed)
                || typeof parsed !== 'object'
            ) {
                throw new Error('Overrides must be a JSON object');
            }
            parsedOverrides = Object.fromEntries(
                Object.entries(parsed).map(([key, value]) => [
                    key,
                    String(value),
                ]),
            );
        } catch (reason: any) {
            setError(reason.message || String(reason));
            return;
        }

        setBusy(true);
        setError(null);
        try {
            await createGraphNode(parentId, schema, {
                name,
                source: source.trim(),
                description: description.trim() || null,
                overrides: parsedOverrides,
                perms: 'rwd',
            }, onCreated);
        } catch (reason: any) {
            setError(reason.message || String(reason));
        } finally {
            setBusy(false);
        }
    };

    return (
        <div class="detail node-creator" data-creator="module">
            <div class="detail-header">
                <div class="detail-name">add module</div>
            </div>
            <div class="detail-type">
                <span style="opacity: 0.6;">under {parentId} · </span>
                module
            </div>

            {error && (
                <div class="detail-section">
                    <div class="detail-error">{error}</div>
                </div>
            )}

            <div class="detail-section">
                <div class="detail-section-title">module</div>
                <label class="detail-field">
                    <span class="detail-field-key">
                        name<span class="detail-field-required">*</span>
                    </span>
                    <input
                        class="widget-input"
                        value={name}
                        onInput={(event: any) => setName(event.currentTarget.value)}
                        autoFocus
                    />
                </label>
                <label class="detail-field">
                    <span class="detail-field-key">
                        source<span class="detail-field-required">*</span>
                    </span>
                    <input
                        class="widget-input"
                        value={source}
                        onInput={(event: any) => setSource(event.currentTarget.value)}
                        placeholder="https://github.com/owner/repo.git@revision"
                    />
                </label>
                <label class="detail-field">
                    <span class="detail-field-key">description</span>
                    <textarea
                        class="widget-input widget-textarea"
                        value={description}
                        onInput={(event: any) => setDescription(event.currentTarget.value)}
                        rows={3}
                    />
                </label>
                <label class="detail-field">
                    <span class="detail-field-key">overrides</span>
                    <textarea
                        class="widget-input widget-textarea"
                        value={overrides}
                        onInput={(event: any) => setOverrides(event.currentTarget.value)}
                        rows={5}
                        spellcheck={false}
                    />
                </label>
            </div>

            <div class="actions">
                <button class="btn primary" onClick={onSave} disabled={busy}>
                    {busy ? 'creating…' : 'create'}
                </button>
                <button class="btn" onClick={onCancel} disabled={busy}>
                    cancel
                </button>
            </div>
        </div>
    );
}
