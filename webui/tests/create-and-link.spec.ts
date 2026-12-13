/**
 * New-node create flow + Var linking — the core stage 4/5 happy path.
 *
 * Verifies:
 *   1. Navigate to a writable namespace, click "+ add", pick a Var.
 *   2. Fill the form (name + value), save → land on the new node.
 *   3. Edit a Var, click 🔗, pick a target → linking saved.
 *
 * Specifically guards:
 *   - The "input gets cleared by the 5s poll" regression we fixed by
 *     extracting NewNodeRouteView to a stable component.
 *   - The "Var.value uses ObjectWidget JSON-textarea" regression we
 *     fixed by mapping TypeVar -> 'string' in the schema introspector.
 *   - The "link button hidden in edit mode" regression where the
 *     inspector was getting node={undefined} in edit mode and
 *     therefore couldn't tell it was a Var.
 */

import { test, expect, type APIRequestContext } from '@playwright/test';

async function seedVar(api: APIRequestContext, id: string, value: string) {
    const parent = id.split('/').slice(0, -1).join('/');
    const name = id.split('/').pop()!;
    const r = await api.post('/api/graph/nodes', {
        data: {
            id,
            type: 'var',
            config: { name, value },
            parents: parent ? [parent] : [],
            perms: 'rwd',
        },
    });
    if (!r.ok()) {
        throw new Error(`seedVar ${id} failed: ${r.status()} ${await r.text()}`);
    }
}

async function deleteIfPresent(
    api: APIRequestContext,
    id: string,
    type = 'var',
) {
    // Test nodes may have been created with default perms (rw-) and
    // therefore not be deletable. Make them deletable first.
    await api.put(`/api/graph/nodes/${id}`, { data: { type, perms: 'rwd' } });
    const response = await api.delete(`/api/graph/nodes/${id}`);
    if (response.status() === 404) return;
    if (!response.ok()) {
        throw new Error(`delete ${id} failed: ${response.status()} ${await response.text()}`);
    }
}

test.beforeEach(async ({ page, request }) => {
    // Best-effort cleanup of test nodes from a previous run. Server
    // reuses state across runs in dev (reuseExistingServer: true) so
    // tests must be idempotent.
    await deleteIfPresent(request, 'settings/test_var');
    await deleteIfPresent(request, 'settings/source_var');
    await deleteIfPresent(request, 'settings/target_var');
    await deleteIfPresent(request, 'settings/composition_var');
    await deleteIfPresent(
        request,
        'settings/creator_test_namespace',
        'namespace',
    );
    await deleteIfPresent(
        request,
        'modules/creator_test_module',
        'module',
    );
    await page.goto('/');
});

test('deep links and sibling pivots preserve canonical ownership hierarchy', async ({ page }) => {
    await page.goto('/#/system/docker');
    await expect(page.locator('.pivot-tab').nth(1)).toHaveText('system');

    let pivots = await page.locator('.pivot-tab').allTextContents();
    expect(pivots.slice(0, 3)).toEqual(['home', 'system', 'docker']);

    await page.locator('.pivot-tab', { hasText: /^envoy$/ }).click();
    await expect(page).toHaveURL(/system\/envoy/);

    pivots = await page.locator('.pivot-tab').allTextContents();
    expect(pivots.slice(0, 3)).toEqual(['home', 'system', 'envoy']);
});

test('namespace add picker respects creatable child type policy', async ({ page }) => {
    await page.goto('/#/modules');
    await page.locator('.tile-add').click();

    await expect(page).toHaveURL(/_new\/modules\/module/);
    await expect(page.locator('[data-creator="module"]')).toBeVisible();
    await expect(page.locator('.modal')).toHaveCount(0);
});

test('settings may create only namespaces and vars', async ({ page }) => {
    await page.goto('/#/settings');
    await page.locator('.tile-add').click();

    const types = await page.locator('.type-picker-row').evaluateAll(rows =>
        rows.map(row => row.getAttribute('data-type')),
    );
    expect(types).toEqual(['namespace', 'var']);
});

test('catalog URL Var uses the ordered JSON array editor', async ({ page }) => {
    await page.goto('/#/settings/zp_catalog_urls');
    await expect(page.locator('.detail-promoted-property .json-array-view'))
        .toContainText('https://github.com/zeropoint-os/catalog.git');

    await page.getByRole('button', { name: /^edit$/i }).click();
    await expect(page.locator('.composition-editor')).toHaveCount(0);
    const rows = page.locator('.json-array-row');
    await expect(rows).toHaveCount(1);
    await expect(rows.first().locator('.widget-input')).toHaveValue(
        'https://github.com/zeropoint-os/catalog.git',
    );
    await page.getByRole('button', { name: '+ add item' }).click();
    await expect(rows).toHaveCount(2);
    await rows.nth(1).locator('.widget-input').fill(
        'https://example.invalid/catalog.git',
    );
    await page.getByRole('button', { name: 'move item 2 up' }).click();
    await expect(rows.first().locator('.widget-input')).toHaveValue(
        'https://example.invalid/catalog.git',
    );
    await page.getByRole('button', { name: 'remove item 1' }).click();
    await expect(rows).toHaveCount(1);
    await expect(rows.first().locator('.widget-input')).toHaveValue(
        'https://github.com/zeropoint-os/catalog.git',
    );
});

test('decorated node types use custom frontend creators', async ({ page }) => {
    await page.goto('/#/settings');
    await page.locator('.tile-add').click();
    await page.locator('.type-picker-row[data-type="namespace"]').click();
    await expect(page.locator('[data-creator="namespace"]')).toBeVisible();

    await page.goto('/#/modules');
    await page.locator('.tile-add').click();
    await expect(page.locator('[data-creator="module"]')).toBeVisible();
});

test('custom creators submit ordinary typed node requests', async ({
    page, request,
}) => {
    await page.goto('/#/_new/settings/namespace');
    await page.locator('[data-creator="namespace"] .widget-input').first()
        .fill('creator_test_namespace');
    await page.locator('[data-creator="namespace"] .widget-textarea')
        .fill('Created by NamespaceCreator');
    await page.getByRole('button', { name: /^create$/ }).click();
    await expect(page).toHaveURL(/settings\/creator_test_namespace/);

    const namespace = await (
        await request.get('/api/graph/nodes/settings/creator_test_namespace')
    ).json();
    expect(namespace.type).toBe('Namespace');
    expect(namespace.config.description).toBe('Created by NamespaceCreator');
    expect(namespace.config.creatable_child_types).toEqual([
        'namespace',
        'var',
    ]);
    expect(namespace.default_property).toBe('children');
    expect(namespace.perms).toBe('rwd');

    await page.goto('/#/settings/creator_test_namespace');
    await expect(page.locator('.tile-add')).toBeVisible();
    await page.locator('.tile-add').click();
    const nestedTypes = await page.locator('.type-picker-row').evaluateAll(
        rows => rows.map(row => row.getAttribute('data-type')),
    );
    expect(nestedTypes).toEqual(['namespace', 'var']);
    await page.getByRole('button', { name: 'close' }).click();

    await page.goto('/#/_new/modules/module');
    const moduleCreator = page.locator('[data-creator="module"]');
    await moduleCreator.locator('.widget-input').nth(0)
        .fill('creator_test_module');
    await moduleCreator.locator('.widget-input').nth(1)
        .fill('https://example.invalid/module.git@revision');
    await moduleCreator.locator('.widget-textarea').nth(0)
        .fill('Created by ModuleCreator');
    await moduleCreator.locator('.widget-textarea').nth(1)
        .fill('{"greeting":"hello"}');
    await page.getByRole('button', { name: /^create$/ }).click();
    await expect(page).toHaveURL(/modules\/creator_test_module/);

    const module = await (
        await request.get('/api/graph/nodes/modules/creator_test_module')
    ).json();
    expect(module.type).toBe('Module');
    expect(module.config.source).toBe(
        'https://example.invalid/module.git@revision',
    );
    expect(module.config.overrides).toEqual({ greeting: 'hello' });
    expect(module.perms).toBe('rwd');
});

test('+add → fill form → save lands on the new node, inputs survive polling', async ({ page }) => {
    // Navigate into `settings` — Tile is a div, locate by its text.
    await page.locator('.tile', { hasText: 'settings' }).first().click();
    await expect(page).toHaveURL(/#?\/settings/);

    // Children is the namespace's promoted default property.
    await page.locator('.tile-add').click();
    await page.locator('.type-picker-row[data-type="var"]').click();
    await expect(page).toHaveURL(/_new\/settings\/var/);

    // Fill name + value. The inputs must survive the 5-second polling
    // re-render that previously cleared them (NewNodeRouteView extracted
    // to a stable component) AND the value field must use the StringWidget
    // path, not the JSON-parsing ObjectWidget (TypeVar → "string" in the
    // schema introspector).
    const nameInput = page.locator('.widget-input').first();
    const valueInput = page.locator('.composition-editor');
    await nameInput.fill('test_var');
    await valueInput.click();
    await valueInput.pressSequentially('hello playwright');

    // Wait through one full poll cycle to catch the polling regression.
    await page.waitForTimeout(6000);
    await expect(nameInput).toHaveValue('test_var');
    await expect(valueInput).toHaveText('hello playwright');

    await page.getByRole('button', { name: /^save$/i }).click();

    // Should land on the new node.
    await expect(page).toHaveURL(/settings\/test_var/);
    const created = await (
        await page.request.get('/api/graph/nodes/settings/test_var')
    ).json();
    expect(created.perms).toBe('rwd');
    expect(created.effective_perms).toBe('rwd');
    await expect(page.getByRole('button', { name: /^remove$/i })).toBeEnabled();
});

test('Add Var composes literal text with reference chips', async ({
    page, request,
}) => {
    await page.goto('/#/_new/settings/var');
    await page.locator('.widget-input').first().fill('composition_var');

    const editor = page.locator('.composition-editor');
    await editor.click();
    await editor.pressSequentially('arch: ');
    await expect(editor).toHaveText('arch: ');
    await page.getByRole('button', { name: 'insert Var reference' }).click();
    await page.locator('.type-picker-row', { hasText: 'settings/zp_arch' }).click();
    const caret = await editor.evaluate(element => {
        const chip = element.querySelector('.composition-chip');
        const selection = window.getSelection();
        return {
            afterChip: selection?.anchorNode === chip?.nextSibling,
            offset: selection?.anchorOffset,
            trailingText: chip?.nextSibling?.textContent,
        };
    });
    expect(caret).toEqual({
        afterChip: true,
        offset: 1,
        trailingText: '\u200b',
    });
    await editor.press('Backspace');
    await expect(editor.locator('.composition-chip')).toHaveCount(0);
    await expect(editor).toHaveText('arch: ');

    await editor.press('End');
    await page.getByRole('button', { name: 'insert Var reference' }).click();
    await page.locator('.type-picker-row', { hasText: 'settings/zp_arch' }).click();
    const removeChip = page.getByRole('button', {
        name: 'Remove reference zp_arch',
    });
    await expect(removeChip).toBeVisible();
    await removeChip.click();
    await expect(editor.locator('.composition-chip')).toHaveCount(0);
    await expect(editor).toHaveText('arch: ');

    await editor.press('End');
    await page.getByRole('button', { name: 'insert Var reference' }).click();
    await page.locator('.type-picker-row', { hasText: 'settings/zp_arch' }).click();
    await editor.pressSequentially('!');
    await page.getByRole('button', { name: /^save$/i }).click();

    await expect(page).toHaveURL(/settings\/composition_var/);
    const created = await (
        await request.get('/api/graph/nodes/settings/composition_var')
    ).json();
    expect(created.config.value).toEqual({
        kind: 'composition',
        parts: [
            { literal: 'arch: ' },
            { ref: 'settings/zp_arch' },
            { literal: '!' },
        ],
    });
    expect(created.links).toContain('settings/zp_arch');

    await page.getByRole('button', { name: /^edit$/i }).click();
    await expect(page.locator('.composition-editor')).toContainText(
        'arch: zp_arch!',
    );
    await page.getByRole('button', { name: 'insert Var reference' }).click();
    await expect(
        page.locator('.type-picker-row', { hasText: 'settings/composition_var' }),
    ).toHaveCount(0);
});

test('edit Var → 🔗 link → pick target → unlink', async ({ page, request }) => {
    // Seed: two Vars under settings — source and target.
    await seedVar(request, 'settings/source_var', 'original value');
    await seedVar(request, 'settings/target_var', 'value-from-target');

    // Navigate to the source Var.
    await page.goto('/#/settings/source_var');
    await expect(page.locator('.detail-name')).toContainText(
        'source_var',
        { timeout: 10_000 },
    );

    // Click edit. The link button should now appear next to the value input.
    await page.getByRole('button', { name: /^edit$/i }).click();

    // The link button is an .icon-btn next to the value input.
    const linkBtn = page.locator('.value-with-link .icon-btn').first();
    await expect(linkBtn).toBeVisible();
    await linkBtn.click();

    // The Var picker modal opens. Pick target_var.
    await expect(page.locator('.modal-title')).toContainText(/link.*to/i);
    await page.locator('.type-picker-row', { hasText: 'settings/target_var' }).click();

    // After a successful link the inspector exits edit mode so the
    // stale draft can't be re-applied via Save (which would clobber
    // the just-linked value=null back to the literal).
    await expect(page.getByRole('button', { name: /^edit$/i })).toBeVisible();

    // Confirm the API actually persisted the link AND value is null.
    const after = await request.get('/api/graph/nodes/settings/source_var');
    const body = await after.json();
    expect(body.links).toContain('settings/target_var');
    expect(body.config.value).toBeNull();

    // Now unlink via the API to test the inverse (UI path tested above).
    const un = await request.put('/api/graph/nodes/settings/source_var', {
        data: { type: 'var', config: { value: null }, parents: ['settings'] },
    });
    expect(un.ok()).toBeTruthy();
});

test('linking clears the draft so Save cannot re-apply the literal', async ({ page, request }) => {
    // This was the actual bug seen against echo: user edits greeting,
    // the draft captures value='hello from zeropoint', user clicks 🔗
    // and picks a target, then clicks Save. The Save sent the stale
    // draft via PUT /api/graph/<id> and put the literal back, leaving
    // the node both linked AND literal — Var.resolve() prefers the
    // literal, so the link was effectively ignored.

    await seedVar(request, 'settings/source_var', 'original value');
    await seedVar(request, 'settings/target_var', 'value-from-target');

    await page.goto('/#/settings/source_var');
    await page.getByRole('button', { name: /^edit$/i }).click();

    // Confirm the literal is in the draft (input shows original value).
    const valueInput = page.locator('.widget-input').nth(1);
    await expect(valueInput).toHaveValue('original value');

    // Link.
    await page.locator('.value-with-link .icon-btn').first().click();
    await page.locator('.type-picker-row', { hasText: 'settings/target_var' }).click();

    // We should now be out of edit mode (no Save button to click).
    await expect(page.getByRole('button', { name: /^save$/i })).toHaveCount(0);

    // Verify the persisted state is correct: linked, no literal.
    const body = await (await request.get('/api/graph/nodes/settings/source_var')).json();
    expect(body.links).toContain('settings/target_var');
    expect(body.config.value).toBeNull();
});
