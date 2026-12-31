/**
 * Resolve status rails on Metro tiles.
 *
 * `/api/graph/resolve` (and, where needed, `/api/graph`) are mocked over
 * the real seeded agent so every Resolve state can be shown
 * deterministically. Seeded roots: settings, modules, system, hardware.
 */

import { test, expect, type Page, type Route } from '@playwright/test';

type Command = { id: string; status: string; node_status?: string };

const RESOLVE_URL = /\/api\/graph\/resolve$/;
const GRAPH_URL = /\/api\/graph$/;

function resolveBody(status: string, nodes: Command[]) {
    return {
        ok: status === 'succeeded',
        accepted: true,
        status,
        target_revision: 1,
        desired_revision: 1,
        applied_revision: 1,
        created_at: '2026-12-28T00:00:00Z',
        updated_at: '2026-12-28T00:00:00Z',
        diff: { added: [], removed: [], changed: [] },
        summary: {},
        needs_reboot: nodes.some(n => n.node_status === 'pending_reboot'),
        nodes: nodes.map(n => ({
            action: 'resolve', progress: 0, node_status: null, ...n,
        })),
    };
}

/** Serve a mutable Resolve state; returns a setter and a request counter. */
async function mockResolve(page: Page, initial: object | null) {
    let current = initial;
    let requests = 0;
    await page.route(RESOLVE_URL, async (route: Route) => {
        if (route.request().method() !== 'GET') return route.continue();
        requests += 1;
        if (current === null) {
            return route.fulfill({
                status: 404,
                json: { code: 'not_found', message: 'no Resolve exists' },
            });
        }
        return route.fulfill({ json: current });
    });
    return {
        set: (value: object | null) => { current = value; },
        count: () => requests,
    };
}

/**
 * Patch the real graph: every node starts settled (other specs leave their
 * own unresolved nodes behind), then the given statuses and extra edges.
 */
async function mockGraph(
    page: Page,
    statuses: Record<string, string> = {},
    extraEdges: { source: string; target: string }[] = [],
) {
    await page.route(GRAPH_URL, async (route: Route) => {
        const response = await route.fetch();
        const graph = await response.json();
        for (const node of graph.nodes) {
            node.status = statuses[node.id] ?? 'success';
        }
        graph.edges.push(...extraEdges.map(e => ({ ...e, kind: 'link' })));
        await route.fulfill({ response, json: graph });
    });
}

function tile(page: Page, name: string) {
    return page.locator('.tile', {
        has: page.locator('.tile-name', { hasText: new RegExp(`^${name}$`) }),
    });
}

function rail(page: Page, name: string) {
    return tile(page, name).locator('.tile-rail');
}

async function segmentWidths(page: Page, name: string): Promise<number[]> {
    return rail(page, name).locator('.rail-segment').evaluateAll(
        els => els.map(el => el.getBoundingClientRect().width));
}

test('all-success subtrees show one solid green baseline', async ({ page }) => {
    await mockGraph(page);
    await mockResolve(page, null);
    await page.goto('/');
    for (const name of ['settings', 'modules', 'system', 'hardware']) {
        const r = rail(page, name);
        await expect(r).toHaveAttribute('data-states', 'success');
        await expect(r.locator('.rail-segment')).toHaveCount(1);
        await expect(r.locator('.rail-success')).toHaveCount(1);
        await expect(r).toHaveAttribute('aria-label', 'Status: all succeeded');
    }
    const railBox = (await rail(page, 'system').boundingBox())!;
    const greenBox = (await rail(page, 'system').locator('.rail-success')
        .boundingBox())!;
    expect(greenBox.width).toBeCloseTo(railBox.width, 0);
});

test('active Resolve states propagate up the ownership path only',
    async ({ page }) => {
        // A dependency link from system/envoy into settings must not carry
        // system/envoy's state into the settings tile.
        await mockGraph(page, {}, [
            { source: 'system/envoy', target: 'settings/zp_arch' },
        ]);
        await mockResolve(page, resolveBody('running', [
            { id: 'system/envoy', status: 'failed' },
            { id: 'hardware/disks', status: 'running' },
            { id: 'settings/zp_arch', status: 'succeeded' },
        ]));
        await page.goto('/');

        await expect(rail(page, 'system')).toHaveAttribute('data-states',
            'error');
        await expect(rail(page, 'hardware')).toHaveAttribute('data-states',
            'running');
        await expect(rail(page, 'settings')).toHaveAttribute('data-states',
            'success');
        await expect(rail(page, 'modules')).toHaveAttribute('data-states',
            'success');

        // Inside system: only the owning tile shows the failure.
        await tile(page, 'system').click();
        await expect(rail(page, 'envoy')).toHaveAttribute('data-states',
            'error');
        await expect(rail(page, 'docker')).toHaveAttribute('data-states',
            'success');
    });

test('mixed states show one equal fixed segment per category, no counts',
    async ({ page }) => {
        await mockResolve(page, resolveBody('running', [
            { id: 'hardware/disks', status: 'failed' },
            { id: 'hardware/gpus', status: 'waiting',
              node_status: 'pending_reboot' },
            { id: 'hardware/networks', status: 'running' },
            { id: 'hardware/pcis', status: 'running' },
            { id: 'hardware/system', status: 'running' },
            { id: 'hardware/usbs', status: 'queued' },
        ]));
        await page.goto('/');
        const r = rail(page, 'hardware');
        await expect(r).toHaveAttribute('data-states',
            'error waiting running queued');
        await expect(r).toHaveAttribute('aria-label',
            'Status: error, waiting, running, queued');
        const widths = await segmentWidths(page, 'hardware');
        expect(widths).toHaveLength(4);
        for (const width of widths) expect(width).toBeCloseTo(widths[0], 1);
        // No digits or progress anywhere on the rail.
        await expect(r).toHaveText('');
    });

test('segment widths never change with counts or progress',
    async ({ page }) => {
        const state = await mockResolve(page, resolveBody('running', [
            { id: 'hardware/disks', status: 'running' },
        ]));
        await page.goto('/');
        await expect(rail(page, 'hardware')).toHaveAttribute('data-states',
            'running');
        const one = await segmentWidths(page, 'hardware');

        state.set(resolveBody('running', [
            'disks', 'gpus', 'networks', 'pcis', 'system', 'usbs',
        ].map(id => ({ id: `hardware/${id}`, status: 'running' }))));
        await page.waitForTimeout(1500);
        expect(await segmentWidths(page, 'hardware')).toEqual(one);
    });

test('running is an indeterminate sliding marquee', async ({ page }) => {
    await mockResolve(page, resolveBody('running', [
        { id: 'system/envoy', status: 'running' },
    ]));
    await page.goto('/');
    const segment = rail(page, 'system').locator('.rail-running');
    await expect(segment).toHaveCount(1);
    const animation = await segment.evaluate(el => {
        const style = getComputedStyle(el, '::after');
        return {
            name: style.animationName,
            iterations: style.animationIterationCount,
        };
    });
    expect(animation).toEqual({
        name: 'rail-marquee', iterations: 'infinite',
    });
});

test('running marquee is static under reduced motion', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await mockResolve(page, resolveBody('running', [
        { id: 'system/envoy', status: 'running' },
    ]));
    await page.goto('/');
    const segment = rail(page, 'system').locator('.rail-running');
    await expect(segment).toHaveCount(1);
    expect(await segment.evaluate(
        el => getComputedStyle(el, '::after').animationName)).toBe('none');
});

test('waiting for a reboot and a paused Resolve are yellow',
    async ({ page }) => {
        const state = await mockResolve(page, resolveBody('waiting', [
            { id: 'hardware/gpus', status: 'waiting',
              node_status: 'pending_reboot' },
        ]));
        await page.goto('/');
        await expect(rail(page, 'hardware')).toHaveAttribute('data-states',
            'waiting');
        await expect(rail(page, 'hardware').locator('.rail-waiting'))
            .toHaveCount(1);

        // Paused: commands that have not started are held, not queued.
        state.set(resolveBody('paused', [
            { id: 'system/envoy', status: 'queued' },
        ]));
        await expect(rail(page, 'system')).toHaveAttribute('data-states',
            'waiting');
    });

test('an active startup Resolve shows on initial load', async ({ page }) => {
    await mockResolve(page, resolveBody('running', [
        { id: 'system/envoy', status: 'running' },
        { id: 'hardware/disks', status: 'queued' },
    ]));
    await page.goto('/');
    await expect(rail(page, 'system')).toHaveAttribute('data-states',
        'running', { timeout: 1500 });
    await expect(rail(page, 'hardware')).toHaveAttribute('data-states',
        'queued');
});

test('terminal or absent Resolve uses the graph node statuses',
    async ({ page }) => {
        await mockGraph(page, {
            'system/envoy': 'error',
            'hardware/gpus': 'pending_reboot',
        });
        // A finished Resolve's command states are history, not shown.
        const state = await mockResolve(page, resolveBody('failed', [
            { id: 'settings/zp_arch', status: 'failed' },
        ]));
        await page.goto('/');
        await expect(rail(page, 'system')).toHaveAttribute('data-states',
            'error');
        await expect(rail(page, 'hardware')).toHaveAttribute('data-states',
            'waiting');
        await expect(rail(page, 'settings')).toHaveAttribute('data-states',
            'success');

        state.set(null);
        await page.reload();
        await expect(rail(page, 'system')).toHaveAttribute('data-states',
            'error');
    });

test('polls promptly while active and slowly when terminal',
    async ({ page }) => {
        const state = await mockResolve(page, resolveBody('running', [
            { id: 'system/envoy', status: 'running' },
        ]));
        await page.goto('/');
        await expect(rail(page, 'system')).toHaveAttribute('data-states',
            'running');
        let before = state.count();
        await page.waitForTimeout(3500);
        expect(state.count() - before).toBeGreaterThanOrEqual(3);

        state.set(resolveBody('succeeded', []));
        await expect(rail(page, 'system')).toHaveAttribute('data-states',
            'success');
        before = state.count();
        await page.waitForTimeout(3500);
        expect(state.count() - before).toBeLessThanOrEqual(1);
    });

test('starting a Resolve updates rails immediately', async ({ page }) => {
    const state = await mockResolve(page, resolveBody('succeeded', []));
    await page.route(RESOLVE_URL, async (route: Route) => {
        if (route.request().method() !== 'POST') return route.fallback();
        state.set(resolveBody('running', [
            { id: 'system/envoy', status: 'running' },
        ]));
        return route.fulfill({
            status: 202,
            json: resolveBody('running', [
                { id: 'system/envoy', status: 'running' },
            ]),
        });
    });
    await page.goto('/');
    await expect(rail(page, 'system')).toHaveAttribute('data-states',
        'success');
    // Wait past the first idle poll so only the action can refresh quickly.
    await page.waitForTimeout(500);
    await page.getByRole('button', { name: /resolve/ }).click();
    await expect(rail(page, 'system')).toHaveAttribute('data-states',
        'running', { timeout: 1000 });
});

test('rail is informational: tile navigation and accessibility unchanged',
    async ({ page }) => {
        await mockResolve(page, resolveBody('running', [
            { id: 'system/envoy', status: 'failed' },
        ]));
        await page.goto('/');
        const r = rail(page, 'system');
        await expect(r).toHaveAttribute('role', 'img');
        await expect(r).toHaveAttribute('title', 'Status: error');
        await expect(page.getByRole('img', { name: 'Status: error' }))
            .toHaveCount(1);
        expect(await r.evaluate(el => getComputedStyle(el).pointerEvents))
            .toBe('none');

        // Clicking right on the rail still navigates through the tile.
        const box = (await r.boundingBox())!;
        await page.mouse.click(box.x + 5, box.y + box.height / 2);
        await expect(page).toHaveURL(/#\/system$/);
    });

test.describe('on a phone', () => {
    test.use({
        viewport: { width: 390, height: 844 },
        hasTouch: true,
        isMobile: true,
    });

    test('rails render at the tile bottom and taps still navigate',
        async ({ page }) => {
            await mockResolve(page, resolveBody('running', [
                { id: 'hardware/disks', status: 'failed' },
                { id: 'hardware/gpus', status: 'running' },
            ]));
            await page.goto('/');
            const t = tile(page, 'hardware');
            const r = rail(page, 'hardware');
            await expect(r).toBeVisible();
            await expect(r).toHaveAttribute('data-states', 'error running');
            const tileBox = (await t.boundingBox())!;
            const railBox = (await r.boundingBox())!;
            expect(railBox.height).toBeCloseTo(4, 0);
            expect(railBox.y + railBox.height)
                .toBeCloseTo(tileBox.y + tileBox.height, 0);
            await t.tap();
            await expect(page).toHaveURL(/#\/hardware$/);
        });
});
