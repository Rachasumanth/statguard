import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { createHash } from 'node:crypto';
import http from 'node:http';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

import {
    FEATURE_NAME,
    GUARDRAIL_EVENT,
    MODE_CONFIGS,
    PRIMARY_EVENT,
    compareProportionStats,
    mulberry32,
    parseArgs,
    resolveConnectionConfig,
    runSimulation,
} from './simulate.mjs';

const execFileAsync = promisify(execFile);
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SIMULATE_PATH = path.join(__dirname, 'simulate.mjs');

function bucketIdentifier(identifier) {
    const digest = createHash('sha256')
        .update(`${FEATURE_NAME}:${identifier}`)
        .digest();
    const bucket = digest.readUInt32BE(0) % 100;
    return bucket < 50 ? 'control' : 'preloaded_starter';
}

async function startMockFlagsmithServer(options = {}) {
    const expectedKey = options.expectedKey ?? 'test_client_key';
    const flipOnRepeat = options.flipOnRepeat ?? new Set();
    const callCounts = new Map();
    const receivedEvents = [];
    const identityRequests = [];
    const eventBatches = [];

    const server = http.createServer(async (req, res) => {
        const chunks = [];
        for await (const chunk of req) {
            chunks.push(chunk);
        }
        const rawBody = Buffer.concat(chunks).toString('utf8');
        const envKey = req.headers['x-environment-key'];

        if (envKey !== expectedKey) {
            res.writeHead(401, { 'Content-Type': 'application/json' });
            res.end(JSON.stringify({ detail: 'Invalid environment key' }));
            return;
        }

        if (req.method === 'POST' && req.url === '/api/v1/identities/') {
            const payload = JSON.parse(rawBody);
            const identifier = payload.identifier;
            identityRequests.push(identifier);
            const seenCount = (callCounts.get(identifier) ?? 0) + 1;
            callCounts.set(identifier, seenCount);

            let variant = bucketIdentifier(identifier);
            if (seenCount > 1 && flipOnRepeat.has(identifier)) {
                variant = variant === 'control' ? 'preloaded_starter' : 'control';
            }
            const value = variant === 'control' ? 'blank_canvas' : 'preloaded_starter';

            res.writeHead(200, { 'Content-Type': 'application/json' });
            res.end(
                JSON.stringify({
                    identifier,
                    traits: [],
                    flags: [
                        {
                            id: 1,
                            feature: {
                                id: 10,
                                name: FEATURE_NAME,
                                type: 'MULTIVARIATE',
                            },
                            enabled: true,
                            feature_state_value: value,
                            variant,
                            reason: 'SPLIT; weight=50.0',
                            metadata: {
                                experiment: {
                                    id: 1,
                                    name: 'Workspace Onboarding Mode Test',
                                    in_experiment: true,
                                },
                            },
                        },
                    ],
                })
            );
            return;
        }

        if (req.method === 'POST' && req.url === '/api/v1/events') {
            const payload = JSON.parse(rawBody);
            const events = payload.events ?? [];
            eventBatches.push(events.length);
            receivedEvents.push(...events);
            res.writeHead(202, { 'Content-Type': 'application/json' });
            res.end(JSON.stringify({ accepted: events.length, rejected: [] }));
            return;
        }

        res.writeHead(404, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ detail: `Unhandled route ${req.method} ${req.url}` }));
    });

    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    const address = server.address();
    const baseUrl = `http://127.0.0.1:${address.port}`;

    return {
        apiUrl: `${baseUrl}/api/v1/`,
        eventsUrl: `${baseUrl}/api/`,
        receivedEvents,
        identityRequests,
        eventBatches,
        close: () => new Promise((resolve) => server.close(resolve)),
    };
}

test('mulberry32 produces deterministic sequences per seed and varies across seeds', () => {
    const a1 = mulberry32(42);
    const a2 = mulberry32(42);
    const b = mulberry32(99);

    const seqA1 = Array.from({ length: 16 }, () => a1());
    const seqA2 = Array.from({ length: 16 }, () => a2());
    const seqB = Array.from({ length: 16 }, () => b());

    assert.deepEqual(seqA1, seqA2);
    assert.notDeepEqual(seqA1, seqB);
    for (const v of seqA1) {
        assert.ok(v >= 0 && v < 1);
    }
});

test('parseArgs enforces mode defaults and CLI flag validation', () => {
    const mirageArgs = parseArgs(['--mode', 'mirage']);
    assert.equal(mirageArgs.mode, 'mirage');
    assert.equal(mirageArgs.count, MODE_CONFIGS.mirage.defaultCount);
    assert.equal(mirageArgs.count, 502);

    const aaArgs = parseArgs(['--mode', 'aa']);
    assert.equal(aaArgs.count, 600);

    const guardrailArgs = parseArgs(['--mode', 'guardrail']);
    assert.equal(guardrailArgs.count, 800);

    const convergedArgs = parseArgs(['--mode', 'converged']);
    assert.equal(convergedArgs.count, 800);

    const smokeArgs = parseArgs([
        '--mode=smoke',
        '--count=15',
        '--seed=123',
        '--verify-stickiness',
        '--json',
    ]);
    assert.equal(smokeArgs.mode, 'smoke');
    assert.equal(smokeArgs.count, 15);
    assert.equal(smokeArgs.seed, 123);
    assert.equal(smokeArgs.verifyStickiness, true);
    assert.equal(smokeArgs.json, true);

    assert.throws(() => parseArgs(['--mode', 'invalid']), /Invalid|Missing/i);
    assert.throws(() => parseArgs(['--mode', 'smoke', '--count', '0']), /positive integer/i);
    assert.throws(() => parseArgs(['--mode', 'smoke', '--seed', 'abc']), /integer/i);
    assert.throws(() => parseArgs(['--mode', 'smoke', '--seed', '   ']), /integer/i);
    assert.throws(() => parseArgs(['--mode', 'smoke', '--json=false']), /Unknown argument/i);
    assert.throws(() => parseArgs(['--mode', 'smoke', '--unknown']), /Unknown argument/i);
});

test('smoke simulation delivers exposures, conversions, guardrails, and flushes/closes cleanly', async () => {
    const mock = await startMockFlagsmithServer({ expectedKey: 'smoke_key' });
    try {
        const summary = await runSimulation({
            mode: 'smoke',
            count: 20,
            seed: 42,
            apiUrl: mock.apiUrl,
            eventsUrl: mock.eventsUrl,
            envKey: 'smoke_key',
            disableEnvFile: true,
        });

        assert.equal(summary.mode, 'smoke');
        assert.equal(summary.seed, 42);
        assert.equal(summary.total_sessions, 20);
        assert.equal(summary.stickiness_verified, true);
        assert.equal(
            summary.variant_counts.control + summary.variant_counts.preloaded_starter,
            20
        );

        // First 10 visitors get checked twice for stickiness => 20 + 10 = 30 identity API calls.
        assert.equal(mock.identityRequests.length, 30);

        const exposures = mock.receivedEvents.filter((e) => e.event === '$flag_exposure');
        const conversions = mock.receivedEvents.filter((e) => e.event === PRIMARY_EVENT);
        const guardrails = mock.receivedEvents.filter((e) => e.event === GUARDRAIL_EVENT);

        // SDK deduplicates repeated exposures for the first 10 visitors within a batch.
        assert.equal(exposures.length, 20);
        for (const evt of exposures) {
            assert.equal(evt.feature_name, FEATURE_NAME);
            assert.match(evt.identifier, /^sim_smoke_42_\d+$/);
            assert.ok(evt.value === 'control' || evt.value === 'preloaded_starter');
        }

        assert.equal(
            conversions.length,
            summary.conversions.control + summary.conversions.preloaded_starter
        );
        assert.equal(
            guardrails.length,
            summary.guardrail_events.control + summary.guardrail_events.preloaded_starter
        );
        assert.ok(conversions.length > 0);
        assert.ok(guardrails.length > 0);
    } finally {
        await mock.close();
    }
});

test('buffer batching flushes cleanly above maxBuffer=50 with zero dropped events and same-seed determinism', async () => {
    const mock1 = await startMockFlagsmithServer({ expectedKey: 'batch_key' });
    const mock2 = await startMockFlagsmithServer({ expectedKey: 'batch_key' });
    try {
        const opts1 = {
            mode: 'converged',
            count: 140,
            seed: 77,
            apiUrl: mock1.apiUrl,
            eventsUrl: mock1.eventsUrl,
            envKey: 'batch_key',
            disableEnvFile: true,
        };
        const opts2 = {
            ...opts1,
            apiUrl: mock2.apiUrl,
            eventsUrl: mock2.eventsUrl,
        };

        const [summary1, summary2] = await Promise.all([
            runSimulation(opts1),
            runSimulation(opts2),
        ]);

        assert.deepEqual(summary1, summary2);
        assert.ok(mock1.eventBatches.length > 1, 'Expected multiple flushed event batches');
        for (const batchSize of mock1.eventBatches) {
            assert.ok(batchSize <= 50, `Batch size ${batchSize} exceeded maxBuffer 50`);
        }

        const exposures1 = mock1.receivedEvents.filter((e) => e.event === '$flag_exposure');
        const conv1 = mock1.receivedEvents.filter((e) => e.event === PRIMARY_EVENT);
        const guard1 = mock1.receivedEvents.filter((e) => e.event === GUARDRAIL_EVENT);

        assert.equal(exposures1.length, 140);
        assert.equal(conv1.length, summary1.conversions.control + summary1.conversions.preloaded_starter);
        assert.equal(
            guard1.length,
            summary1.guardrail_events.control + summary1.guardrail_events.preloaded_starter
        );
    } finally {
        await Promise.all([mock1.close(), mock2.close()]);
    }
});

test('stickiness verification detects variant mismatch on repeated evaluation', async () => {
    const targetVisitor = 'sim_smoke_42_12';
    const mock = await startMockFlagsmithServer({
        expectedKey: 'sticky_key',
        flipOnRepeat: new Set([targetVisitor]),
    });
    try {
        await assert.rejects(
            () =>
                runSimulation({
                    mode: 'smoke',
                    count: 15,
                    seed: 42,
                    apiUrl: mock.apiUrl,
                    eventsUrl: mock.eventsUrl,
                    envKey: 'sticky_key',
                    verifyStickiness: true,
                    disableEnvFile: true,
                }),
            /Stickiness verification failed for sim_smoke_42_12/
        );
        // Even on failure, `finally` must flush and close buffered exposures before visitor 12.
        const exposures = mock.receivedEvents.filter((e) => e.event === '$flag_exposure');
        assert.ok(exposures.length >= 12);
    } finally {
        await mock.close();
    }
});

test('aa, mirage, guardrail, and converged modes hit required statistical regimes', async () => {
    const mock = await startMockFlagsmithServer({ expectedKey: 'regime_key' });
    try {
        const aa = await runSimulation({
            mode: 'aa',
            seed: 42,
            apiUrl: mock.apiUrl,
            eventsUrl: mock.eventsUrl,
            envKey: 'regime_key',
            disableEnvFile: true,
        });
        const aaInf = compareProportionStats(
            aa.variant_counts.control,
            aa.conversions.control,
            aa.variant_counts.preloaded_starter,
            aa.conversions.preloaded_starter,
            'up'
        );
        assert.ok(aaInf && aaInf.ciLow < 0 && aaInf.ciHigh > 0 && aaInf.chanceToWin < 0.95);

        const mirage = await runSimulation({
            mode: 'mirage',
            seed: 42,
            apiUrl: mock.apiUrl,
            eventsUrl: mock.eventsUrl,
            envKey: 'regime_key',
            disableEnvFile: true,
        });
        assert.equal(mirage.total_sessions, 502);
        const mirageInf = compareProportionStats(
            mirage.variant_counts.control,
            mirage.conversions.control,
            mirage.variant_counts.preloaded_starter,
            mirage.conversions.preloaded_starter,
            'up'
        );
        assert.ok(
            mirageInf &&
                mirageInf.chanceToWin >= 0.78 &&
                mirageInf.chanceToWin <= 0.89 &&
                mirageInf.ciLow < 0 &&
                mirageInf.ciHigh > 0
        );

        const guardrail = await runSimulation({
            mode: 'guardrail',
            seed: 42,
            apiUrl: mock.apiUrl,
            eventsUrl: mock.eventsUrl,
            envKey: 'regime_key',
            disableEnvFile: true,
        });
        const gPrimary = compareProportionStats(
            guardrail.variant_counts.control,
            guardrail.conversions.control,
            guardrail.variant_counts.preloaded_starter,
            guardrail.conversions.preloaded_starter,
            'up'
        );
        const gGuard = compareProportionStats(
            guardrail.variant_counts.control,
            guardrail.guardrail_events.control,
            guardrail.variant_counts.preloaded_starter,
            guardrail.guardrail_events.preloaded_starter,
            'down'
        );
        assert.ok(gPrimary && gPrimary.ciLow > 0 && gPrimary.chanceToWin >= 0.95);
        assert.ok(gGuard && gGuard.ciLow > 0 && gGuard.chanceToWin < 0.05);

        const converged = await runSimulation({
            mode: 'converged',
            seed: 42,
            apiUrl: mock.apiUrl,
            eventsUrl: mock.eventsUrl,
            envKey: 'regime_key',
            disableEnvFile: true,
        });
        const cPrimary = compareProportionStats(
            converged.variant_counts.control,
            converged.conversions.control,
            converged.variant_counts.preloaded_starter,
            converged.conversions.preloaded_starter,
            'up'
        );
        const cGuard = compareProportionStats(
            converged.variant_counts.control,
            converged.guardrail_events.control,
            converged.variant_counts.preloaded_starter,
            converged.guardrail_events.preloaded_starter,
            'down'
        );
        assert.ok(cPrimary && cPrimary.ciLow > 0 && cPrimary.chanceToWin >= 0.95);
        assert.ok(cGuard && cGuard.ciLow <= 0 && cGuard.chanceToWin >= 0.05);
    } finally {
        await mock.close();
    }
});

test('CLI subprocess outputs clean JSON without leaking environment keys', async () => {
    const secretKey = 'secret_client_key_must_not_leak';
    const mock = await startMockFlagsmithServer({ expectedKey: secretKey });
    try {
        const { stdout, stderr } = await execFileAsync(
            process.execPath,
            [
                SIMULATE_PATH,
                '--mode',
                'smoke',
                '--count',
                '20',
                '--seed',
                '7',
                '--api-url',
                mock.apiUrl,
                '--events-url',
                mock.eventsUrl,
                '--env-key',
                secretKey,
                '--verify-stickiness',
                '--json',
            ],
            { env: { PATH: process.env.PATH } }
        );

        assert.equal(stderr, '');
        assert.ok(!stdout.includes(secretKey), 'Secret environment key leaked to stdout');

        const parsed = JSON.parse(stdout);
        assert.deepEqual(Object.keys(parsed).sort(), [
            'conversions',
            'guardrail_events',
            'mode',
            'seed',
            'stickiness_verified',
            'total_sessions',
            'variant_counts',
        ]);
        assert.equal(parsed.mode, 'smoke');
        assert.equal(parsed.seed, 7);
        assert.equal(parsed.total_sessions, 20);
        assert.equal(parsed.stickiness_verified, true);
        assert.equal(mock.identityRequests.length, 40);
    } finally {
        await mock.close();
    }
});

test('resolveConnectionConfig supports oss, cloud, derived events URL, and custom flag name', () => {
    const ossCfg = resolveConnectionConfig(
        { disableEnvFile: true },
        {
            STATGUARD_MODE: 'oss',
            FLAGSMITH_CLIENT_KEY: 'oss_env_key',
            FLAGSMITH_API_URL: 'http://localhost:8080/api/v1/',
            VITE_FLAGSMITH_FLAG_NAME: 'custom_onboarding_flag',
        }
    );
    assert.equal(ossCfg.environmentKey, 'oss_env_key');
    assert.equal(ossCfg.apiUrl, 'http://localhost:8080/api/v1/');
    assert.equal(ossCfg.eventsApiUrl, 'http://localhost:8080/api/');
    assert.equal(ossCfg.featureName, 'custom_onboarding_flag');

    const cloudCfg = resolveConnectionConfig(
        { disableEnvFile: true },
        {
            STATGUARD_MODE: 'cloud',
            VITE_FLAGSMITH_ENV_KEY: 'cloud_env_key',
        }
    );
    assert.equal(cloudCfg.environmentKey, 'cloud_env_key');
    assert.equal(cloudCfg.apiUrl, 'https://edge.api.flagsmith.com/api/v1/');
    assert.equal(cloudCfg.eventsApiUrl, 'https://events.api.flagsmith.com/');
    assert.equal(cloudCfg.featureName, FEATURE_NAME);
});
