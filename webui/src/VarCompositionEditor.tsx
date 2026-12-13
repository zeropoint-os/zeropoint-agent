import { useLayoutEffect, useRef, useState } from 'preact/hooks';
import type { RefObject } from 'preact';
import { memo } from 'preact/compat';
import type { DagNode } from './types';
import { CLOSE_ICON_PATH, LinkIcon } from './icons';
import { VarPicker } from './VarPicker';
import {
    isValueComposition,
    type ValueComposition,
} from './composition';
import { displayName } from './Tile';

const CARET_SENTINEL = '\u200b';

interface Props {
    value: unknown;
    nodes: DagNode[];
    exclude?: Set<string>;
    readOnly?: boolean;
    onChange?: (value: string | ValueComposition) => void;
}

export function VarCompositionEditor({
    value, nodes, exclude = new Set(), readOnly = false, onChange,
}: Props) {
    const editorRef = useRef<HTMLDivElement>(null);
    const caretMarker = useRef<HTMLSpanElement | null>(null);
    const lastEmitted = useRef<string | null>(null);
    const [pickerOpen, setPickerOpen] = useState(false);

    useLayoutEffect(() => {
        const editor = editorRef.current;
        if (!editor) return;
        const serialized = JSON.stringify(value ?? '');
        if (lastEmitted.current === serialized) return;
        renderValue(editor, value, nodes, removeReference);
    }, [value, nodes]);

    if (readOnly) {
        return (
            <span class="composition-value">
                {partsFor(value).map((part, index) => (
                    'literal' in part
                        ? part.literal
                        : (
                            <span
                                class="composition-chip"
                                title={part.ref}
                                key={`${part.ref}-${index}`}
                            >
                                {referenceLabel(part.ref, nodes)}
                            </span>
                        )
                ))}
            </span>
        );
    }

    const emit = () => {
        const editor = editorRef.current;
        if (!editor) return;
        const next = valueFromEditor(editor);
        lastEmitted.current = JSON.stringify(next);
        onChange?.(next);
    };

    const removeReference = (chip: HTMLSpanElement) => {
        const editor = editorRef.current;
        if (!editor || !editor.contains(chip)) return;
        const range = document.createRange();
        range.setStartBefore(chip);
        range.collapse(true);
        const trailing = chip.nextSibling;
        if (trailing?.nodeType === Node.TEXT_NODE) {
            trailing.textContent = (trailing.textContent ?? '')
                .replace(CARET_SENTINEL, '');
        }
        chip.remove();
        editor.normalize();
        const selection = window.getSelection();
        selection?.removeAllRanges();
        selection?.addRange(range);
        editor.focus();
        emit();
    };

    const placeCaretMarker = () => {
        caretMarker.current?.remove();
        caretMarker.current = null;
        const editor = editorRef.current;
        if (!editor) return;
        const selection = window.getSelection();
        let range: Range;
        if (
            selection?.rangeCount
            && editor.contains(selection.anchorNode)
        ) {
            range = selection.getRangeAt(0).cloneRange();
            range.collapse(false);
        } else {
            range = document.createRange();
            range.selectNodeContents(editor);
            range.collapse(false);
        }
        const marker = document.createElement('span');
        marker.contentEditable = 'false';
        marker.dataset.caretMarker = 'true';
        range.insertNode(marker);
        caretMarker.current = marker;
    };

    const openPicker = () => {
        if (!caretMarker.current) placeCaretMarker();
        setPickerOpen(true);
    };

    const handleKeyDown = (event: KeyboardEvent) => {
        if (event.key === 'Enter') {
            event.preventDefault();
            return;
        }
        if (event.key !== 'Backspace' && event.key !== 'Delete') return;
        const editor = editorRef.current;
        if (!editor) return;
        const chip = adjacentChip(
            editor,
            event.key === 'Backspace' ? 'before' : 'after',
        );
        if (!chip) return;
        event.preventDefault();
        removeReference(chip);
    };

    const insertReference = (reference: string) => {
        setPickerOpen(false);
        const editor = editorRef.current;
        if (!editor) return;
        const chip = createChip(reference, nodes, removeReference);
        const trailing = document.createTextNode(CARET_SENTINEL);
        const marker = caretMarker.current;
        if (marker?.isConnected) {
            marker.replaceWith(chip, trailing);
        } else {
            editor.append(chip, trailing);
        }
        caretMarker.current = null;
        const range = document.createRange();
        range.setStart(trailing, trailing.length);
        range.collapse(true);
        const selection = window.getSelection();
        selection?.removeAllRanges();
        selection?.addRange(range);
        editor.focus();
        emit();
    };

    return (
        <>
            <div class="composition-editor-row">
                <EditableSurface
                    editorRef={editorRef}
                    initialize={(editor) => {
                        renderValue(editor, value, nodes, removeReference);
                    }}
                    onInput={emit}
                    onKeyDown={handleKeyDown}
                />
                <button
                    class="icon-btn"
                    type="button"
                    title="insert Var reference"
                    aria-label="insert Var reference"
                    onMouseDown={(event: MouseEvent) => {
                        event.preventDefault();
                        placeCaretMarker();
                    }}
                    onClick={openPicker}
                >
                    <LinkIcon />
                </button>
            </div>
            {pickerOpen && (
                <VarPicker
                    title="insert Var reference"
                    nodes={nodes}
                    exclude={exclude}
                    onClose={() => {
                        caretMarker.current?.remove();
                        caretMarker.current = null;
                        setPickerOpen(false);
                    }}
                    onPick={insertReference}
                />
            )}
        </>
    );
}

const EditableSurface = memo(function EditableSurface({
    editorRef,
    initialize,
    onInput,
    onKeyDown,
}: {
    editorRef: RefObject<HTMLDivElement>;
    initialize: (editor: HTMLDivElement) => void;
    onInput: () => void;
    onKeyDown: (event: KeyboardEvent) => void;
}) {
    useLayoutEffect(() => {
        const editor = editorRef.current;
        if (editor) initialize(editor);
    }, []);

    return (
        <div
            class="composition-editor"
            contentEditable
            role="textbox"
            aria-label="composed value"
            ref={editorRef}
            onInput={onInput}
            onKeyDown={onKeyDown}
            onPaste={(event: ClipboardEvent) => {
                event.preventDefault();
                document.execCommand(
                    'insertText',
                    false,
                    event.clipboardData?.getData('text/plain') ?? '',
                );
            }}
        />
    );
}, () => true);

function adjacentChip(
    editor: HTMLDivElement,
    direction: 'before' | 'after',
): HTMLSpanElement | null {
    const selection = window.getSelection();
    if (!selection?.rangeCount || !selection.isCollapsed) return null;
    const range = selection.getRangeAt(0);
    const container = range.startContainer;
    const offset = range.startOffset;

    let candidate: Node | null = null;
    if (container.nodeType === Node.TEXT_NODE) {
        const text = container.textContent ?? '';
        const adjacentText = direction === 'before'
            ? text.slice(0, offset)
            : text.slice(offset);
        if (adjacentText.split(CARET_SENTINEL).join('') !== '') return null;
        candidate = direction === 'before'
            ? container.previousSibling
            : container.nextSibling;
    } else if (container === editor) {
        candidate = editor.childNodes[
            direction === 'before' ? offset - 1 : offset
        ] ?? null;
    }

    while (
        candidate?.nodeType === Node.TEXT_NODE
        && (candidate.textContent ?? '').split(CARET_SENTINEL).join('') === ''
    ) {
        candidate = direction === 'before'
            ? candidate.previousSibling
            : candidate.nextSibling;
    }
    return (
        candidate instanceof HTMLSpanElement
        && candidate.classList.contains('composition-chip')
    ) ? candidate : null;
}

function partsFor(
    value: unknown,
): ValueComposition['parts'] {
    if (isValueComposition(value)) return value.parts;
    if (value === null || value === undefined) return [{ literal: '' }];
    return [{ literal: String(value) }];
}

function renderValue(
    editor: HTMLDivElement,
    value: unknown,
    nodes: DagNode[],
    onRemove: (chip: HTMLSpanElement) => void,
) {
    editor.replaceChildren();
    for (const part of partsFor(value)) {
        if ('literal' in part) {
            editor.append(document.createTextNode(part.literal));
        } else {
            editor.append(
                createChip(part.ref, nodes, onRemove),
                document.createTextNode(CARET_SENTINEL),
            );
        }
    }
}

function createChip(
    reference: string,
    nodes: DagNode[],
    onRemove: (chip: HTMLSpanElement) => void,
): HTMLSpanElement {
    const chip = document.createElement('span');
    chip.className = 'composition-chip';
    chip.contentEditable = 'false';
    chip.dataset.ref = reference;
    chip.title = reference;
    const label = referenceLabel(reference, nodes);
    chip.append(document.createTextNode(label));
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'composition-chip-remove';
    remove.setAttribute('aria-label', `Remove reference ${label}`);
    remove.title = `Remove reference ${reference}`;
    remove.append(createCloseIcon());
    remove.addEventListener('click', event => {
        event.preventDefault();
        event.stopPropagation();
        onRemove(chip);
    });
    chip.append(remove);
    return chip;
}

function createCloseIcon(): SVGSVGElement {
    const namespace = 'http://www.w3.org/2000/svg';
    const icon = document.createElementNS(namespace, 'svg');
    icon.setAttribute('viewBox', '0 0 100 100');
    icon.setAttribute('width', '13');
    icon.setAttribute('height', '13');
    icon.setAttribute('fill', 'currentColor');
    icon.setAttribute('aria-hidden', 'true');
    const path = document.createElementNS(namespace, 'path');
    path.setAttribute('d', CLOSE_ICON_PATH);
    icon.append(path);
    return icon;
}

function referenceLabel(reference: string, nodes: DagNode[]): string {
    const node = nodes.find(candidate => candidate.id === reference);
    if (node) return displayName(node);
    return reference.split('/').pop() ?? reference;
}

function valueFromEditor(editor: HTMLDivElement): string | ValueComposition {
    const parts: ValueComposition['parts'] = [];
    readParts(editor, parts);
    const merged = mergeLiterals(parts);
    if (!merged.some(part => 'ref' in part)) {
        return merged.map(part => 'literal' in part ? part.literal : '').join('');
    }
    return { kind: 'composition', parts: merged };
}

function readParts(
    parent: Node,
    parts: ValueComposition['parts'],
) {
    for (const child of Array.from(parent.childNodes)) {
        if (child.nodeType === Node.TEXT_NODE) {
            parts.push({
                literal: (child.textContent ?? '')
                    .split(CARET_SENTINEL)
                    .join(''),
            });
            continue;
        }
        if (!(child instanceof HTMLElement)) continue;
        const reference = child.dataset.ref;
        if (reference) {
            parts.push({ ref: reference });
            continue;
        }
        readParts(child, parts);
    }
}

function mergeLiterals(
    parts: ValueComposition['parts'],
): ValueComposition['parts'] {
    const merged: ValueComposition['parts'] = [];
    for (const part of parts) {
        const previous = merged[merged.length - 1];
        if ('literal' in part && previous && 'literal' in previous) {
            previous.literal += part.literal;
        } else {
            merged.push({ ...part });
        }
    }
    return merged;
}
