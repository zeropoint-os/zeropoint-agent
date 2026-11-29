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
        // Run from the repo root so the agent finds webui/dist/. Use
        // MOCK mode so resolve() never hits the network or docker.
        // Seed the canonical graph before the server starts serving.
        // xDS server runs in every mode; no force flag needed. Mock
        // mode just means SystemEnvoy.resolve doesn't touch docker.
        command: `bash -c "set -e; cd .. && rm -rf /tmp/zp-pw && mkdir -p /tmp/zp-pw && export ZEROPOINT_ROOT_PATH=/tmp/zp-pw ZEROPOINT_MODE=mock ZEROPOINT_AGENT_PORT=${agentPort} ZEROPOINT_XDS_PORT=${xdsPort}; python scripts/defaults.py >/dev/null; zeropoint-agent serve --port ${agentPort}"`,
        url: `${baseURL}/api/health`,
        timeout: 30_000,
        reuseExistingServer: !process.env.CI,
        stdout: 'pipe',
        stderr: 'pipe',
    },
});
