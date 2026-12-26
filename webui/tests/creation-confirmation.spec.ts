/**
 * Schema-driven creation confirmation, end to end against the real agent.
 *
 * Node types that require confirmation expose a required request-level
 * `confirm` field constrained to true (`Literal[True]` → `const: true`)
 * whose description is the node's warning. The generic form renders it as
 * a required checkbox and sends it beside `config`; nothing in the UI knows
 * which node types are destructive.
 *
 * The test creates a real `ext4` node under a real partition node through
 * the ordinary `_new/<parent>/<type>` form route, with the server's own
 * OpenAPI schema and create endpoint (no schema grafting, no mocked POST).
 */

import {
    test, expect, type APIRequestContext, type Page, type Request,
} from '@playwright/test';

const DISK = 'confirm_test_disk';
const PARTITION = `${DISK}/partition`;
const FILESYSTEM = `${PARTITION}/data`;

async function remove(api: APIRequestContext, id: string, type: string) {
    await api.put(`/api/graph/nodes/${id}`, { data: { type, perms: 'rwd' } });
    const response = await api.delete(`/api/graph/nodes/${id}`);
    if (response.status() !== 404 && !response.ok()) {
        throw new Error(`delete ${id}: ${response.status()} ${await response.text()}`);
    }
}

async function cleanup(api: APIRequestContext) {
    await remove(api, FILESYSTEM, 'ext4');
    await remove(api, PARTITION, 'partition');
    await remove(api, DISK, 'disk');
}

async function create(api: APIRequestContext, data: Record<string, unknown>) {
    const response = await api.post('/api/graph/nodes', {
        data: { perms: 'rwd', ...data },
    });
    expect(response.ok(), await response.text()).toBeTruthy();
}

function nodePosts(page: Page): Request[] {
    const posts: Request[] = [];
    page.on('request', request => {
        if (
            request.method() === 'POST'
            && new URL(request.url()).pathname === '/api/graph/nodes'
        ) posts.push(request);
    });
    return posts;
}

function fieldInput(page: Page, name: string) {
    return page.locator('.detail-field', {
        has: page.locator('.detail-field-key', { hasText: new RegExp(`^${name}\\*?$`) }),
    }).locator('input');
}

test.beforeEach(async ({ request }) => {
    await cleanup(request);
    await create(request, {
        id: DISK, type: 'disk', config: { stable_id: 'confirm-test-disk' },
        parents: [],
    });
    await create(request, {
        id: PARTITION, type: 'partition', config: { number: 1, size_mb: 64 },
        parents: [DISK],
    });
});

test.afterEach(async ({ request }) => {
    await cleanup(request);
});

test('destructive node shows its warning checkbox and sends confirm:true', async ({
    page, request,
}) => {
    const spec = await (await request.get('/openapi.json')).json();
    const warning = spec.components.schemas.Ext4FilesystemCreateRequest
        .properties.confirm.description;
    expect(warning).toContain('Erases everything');
    const posts = nodePosts(page);

    await page.goto(`/#/_new/${PARTITION}/ext4`);
    const checkbox = page.locator('input[type="checkbox"][name="confirm"]');
    await expect(checkbox).toBeVisible();
    await expect(page.locator('.widget-checkbox', { has: checkbox }))
        .toContainText(warning);
    await expect(checkbox).not.toBeChecked();
    await expect(checkbox).toHaveAttribute('required', '');

    await fieldInput(page, 'name').fill('data');
    await fieldInput(page, 'label').fill('archive');
    const save = page.getByRole('button', { name: /^save$/ });

    await save.click();
    await expect(page.locator('.detail-error'))
        .toContainText("Check 'confirm' to continue");

    // Checking then unchecking still blocks: the value must be true.
    await checkbox.check();
    await checkbox.uncheck();
    await save.click();
    await expect(page.locator('.detail-error'))
        .toContainText("Check 'confirm' to continue");
    expect(posts).toEqual([]);

    await checkbox.check();
    await save.click();
    await expect(page).toHaveURL(new RegExp(`#/${FILESYSTEM}$`));
    expect(posts).toHaveLength(1);
    expect(posts[0].postDataJSON()).toEqual({
        confirm: true,
        id: FILESYSTEM,
        type: 'ext4',
        config: { label: 'archive' },
        parents: [PARTITION],
        perms: 'rwd',
    });

    const stored = await request.get(`/api/graph/nodes/${FILESYSTEM}`);
    expect(stored.ok()).toBeTruthy();
    const node = await stored.json();
    expect(node.type).toBe('Ext4Filesystem');
    expect(node.config).toMatchObject({ label: 'archive' });
    expect(node.config).not.toHaveProperty('confirm');
    expect(node.config).not.toHaveProperty('name');

    // The confirmation is creation-only: the node view shows no checkbox.
    await expect(page.locator('input[type="checkbox"][name="confirm"]'))
        .toHaveCount(0);
});

test('server rejects a destructive create without confirm:true', async ({
    request,
}) => {
    const body = {
        id: FILESYSTEM, type: 'ext4', config: {}, parents: [PARTITION],
        perms: 'rwd',
    };
    for (const confirm of [undefined, false]) {
        const response = await request.post('/api/graph/nodes', {
            data: confirm === undefined ? body : { ...body, confirm },
        });
        expect(response.status()).toBe(422);
        expect(await response.text()).toContain('confirm');
    }
    expect((await request.get(`/api/graph/nodes/${FILESYSTEM}`)).status())
        .toBe(404);
});

test('ordinary node types have no confirmation field', async ({ page }) => {
    const posts = nodePosts(page);
    await page.route('**/api/graph/nodes', async route => {
        if (route.request().method() !== 'POST') return route.continue();
        await route.fulfill({ json: { ok: true, node_id: 'settings/plain_var' } });
    });

    await page.goto('/#/_new/settings/var');
    await expect(fieldInput(page, 'name')).toBeVisible();
    await expect(page.locator('input[type="checkbox"]')).toHaveCount(0);

    await fieldInput(page, 'name').fill('plain_var');
    await page.getByRole('button', { name: /^save$/ }).click();
    await expect.poll(() => posts.length).toBe(1);
    expect(posts[0].postDataJSON()).not.toHaveProperty('confirm');
});
