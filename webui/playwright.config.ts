import { defineConfig, devices } from '@playwright/test';

const agentPort = process.env.ZEROPOINT_WEBUI_TEST_PORT || '2371';
const xdsPort = process.env.ZEROPOINT_TEST_XDS_PORT || '2372';
const baseURL = `http://127.0.0.1:${agentPort}`;

/**
 * Playwright config for the zeropoint-agent WebUI.
 *
 * Tests run against a local agent server. We spawn one per test run via
 * `webServer` so each test starts from a clean, isolated graph.
 *
 * The agent serves the static WebUI bundle from `webui/dist/`, so make
 * sure to `npm run build` before running tests (or run them through
 * `npm test`, which builds first via the script in package.json).
 */
export default defineConfig({
    testDir: './tests',
    fullyParallel: false,        // single shared server; tests touch shared graph state.
    forbidOnly: !!process.env.CI,
    retries: process.env.CI ? 1 : 0,
    workers: 1,                  // serial — same reason.
    reporter: process.env.CI ? 'list' : 'list',
    timeout: 60_000,             // module install can take a while.
    use: {
        baseURL,
        trace: 'on-first-retry',
        screenshot: 'only-on-failure',
    },
    projects: [
        {
            name: 'chromium',
            use: { ...devices['Desktop Chrome'] },
        },
    ],
    webServer: {
        // Spin up the agent on a clean tmp data dir for each test run.
        // Run from the repo root so the agent finds webui/dist/. The test
        // agent injects a fake node runner, so a Resolve never touches the
        // host (docker, disks, network). Seed the canonical graph before
        // the server starts serving.
        command: `bash -c "set -e; cd .. && rm -rf /tmp/zp-pw && mkdir -p /tmp/zp-pw && export ZEROPOINT_ROOT_PATH=/tmp/zp-pw ZEROPOINT_AGENT_PORT=${agentPort} ZEROPOINT_XDS_PORT=${xdsPort}; python scripts/defaults.py >/dev/null; python scripts/test-agent.py --port ${agentPort}"`,
        url: `${baseURL}/api/health`,
        timeout: 30_000,
        reuseExistingServer: !process.env.CI,
        stdout: 'pipe',
        stderr: 'pipe',
    },
});
