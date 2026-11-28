import { readFileSync } from 'node:fs';
import path from 'node:path';
import { defineConfig, devices } from '@playwright/test';

function configuredPort(name: string): string {
    if (process.env[name]) return process.env[name]!;
    const envPath = path.resolve(__dirname, '../.devcontainer/ports.env');
    const values = Object.fromEntries(
        readFileSync(envPath, 'utf8')
            .split('\n')
            .filter(Boolean)
            .map(line => line.split('=', 2)),
    );
    if (!values[name]) throw new Error(`${name} is missing from ${envPath}`);
    return values[name];
}

const agentPort = configuredPort('ZEROPOINT_WEBUI_TEST_PORT');
const xdsPort = configuredPort('ZEROPOINT_TEST_XDS_PORT');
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
        // We also seed the two root namespaces here, before the server
        // starts serving — tests assume settings/ and modules/ exist.
        // xDS server runs in every mode; no force flag needed. Mock
        // mode just means SystemEnvoy.resolve doesn't touch docker.
        command: `bash -c "set -e; cd .. && rm -rf /tmp/zp-pw && mkdir -p /tmp/zp-pw && export ZEROPOINT_ROOT_PATH=/tmp/zp-pw ZEROPOINT_MODE=mock ZEROPOINT_AGENT_PORT=${agentPort} ZEROPOINT_XDS_PORT=${xdsPort} ZEROPOINT_AGENT_LOCAL=1; zeropoint-agent node ensure namespace settings -c name=settings -c 'description=Global configuration and detected system values.' --perms rw* >/dev/null; zeropoint-agent node ensure namespace modules -c name=modules -c 'description=Installed application modules.' --perms rw* >/dev/null; zeropoint-agent node ensure namespace system -c name=system -c 'description=Agent-managed system services and infrastructure.' --perms rw- >/dev/null; zeropoint-agent node ensure docker system/docker -p system --perms r-- >/dev/null; zeropoint-agent node ensure docker_network system/zeropoint_network -p system -p system/docker -c name=zeropoint-network -c driver=bridge --perms r-- >/dev/null; zeropoint-agent node ensure envoy system/envoy -p system -p system/docker -p system/zeropoint_network -c xds_port=${xdsPort} -c http_port=80 -c https_port=443 --perms r-- >/dev/null; unset ZEROPOINT_AGENT_LOCAL; zeropoint-agent serve --port ${agentPort}"`,
        url: `${baseURL}/api/health`,
        timeout: 30_000,
        reuseExistingServer: !process.env.CI,
        stdout: 'pipe',
        stderr: 'pipe',
    },
});
