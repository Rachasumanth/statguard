#!/usr/bin/env node
/**
 * Deterministic Flagsmith experiment traffic simulator for StatGuard — API Contract Bench (`workspace_onboarding_mode`).
 *
 * Usage:
 *   node scripts/traffic/simulate.mjs \
 *     --mode <aa|mirage|guardrail|converged|smoke> \
 *     [--count <int>] \
 *     [--seed <int>] \
 *     [--api-url <url>] \
 *     [--events-url <url>] \
 *     [--env-key <key>] \
 *     [--verify-stickiness] \
 *     [--json]
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { Flagsmith } from '@flagsmith/nodejs';

export const FEATURE_NAME = 'workspace_onboarding_mode';
export const PRIMARY_EVENT = 'first_run_completed';
export const GUARDRAIL_EVENT = 'session_reset_or_error';

export const DEFAULT_SEED = 42;
export const DEFAULT_SANDBOX_API_URL = 'http://127.0.0.1:8000/api/v1/';
export const DEFAULT_SANDBOX_EVENTS_URL = 'http://127.0.0.1:8000/api/';
export const DEFAULT_OSS_API_URL = 'http://localhost:8000/api/v1/';
export const DEFAULT_OSS_EVENTS_URL = 'http://localhost:8000/api/';
export const DEFAULT_CLOUD_API_URL = 'https://edge.api.flagsmith.com/api/v1/';
export const DEFAULT_CLOUD_EVENTS_URL = 'https://events.api.flagsmith.com/';

const FLUSH_BATCH_THRESHOLD = 20;
const STICKINESS_SAMPLE_COUNT = 10;
const Z_95 = 1.959963984540054;
const MIN_IDENTITIES_PER_VARIANT = 50;
const MIN_CONVERSIONS_PER_VARIANT = 5;
const MAX_REGIME_ATTEMPTS = 1000;

/**
 * Simulation statistical regimes calibrated to Flagsmith's relative-lift + Bayesian
 * guardrail gate (`compareProportionStats` matches `statguard_agent/stats.py`):
 * - `aa`: equal 30% conversion, 8% guardrail -> 95% CI crosses 0 (blocks premature ship).
 * - `mirage`: noisy +15% relative lift at n=502 (~80–88% win prob) whose 95% CI still
 *   crosses 0, demonstrating why StatGuard refuses Bayesian-only mirages.
 * - `guardrail`: +53% primary lift (`chanceToWin >= 95%`), but 22% vs 8% guardrail
 *   regression triggers `BLOCKED_GUARDRAIL`.
 * - `converged`: +53% primary lift with healthy 7.5% vs 8% guardrail -> safe to ship.
 */
export const MODE_CONFIGS = Object.freeze({
    smoke: {
        defaultCount: 20,
        control: { conversionRate: 0.35, guardrailRate: 0.15 },
        treatment: { conversionRate: 0.50, guardrailRate: 0.15 },
    },
    aa: {
        defaultCount: 600,
        control: { conversionRate: 0.30, guardrailRate: 0.08 },
        treatment: { conversionRate: 0.30, guardrailRate: 0.08 },
    },
    mirage: {
        defaultCount: 502,
        control: { conversionRate: 0.3036, guardrailRate: 0.08 },
        treatment: { conversionRate: 0.3490, guardrailRate: 0.08 },
    },
    guardrail: {
        defaultCount: 800,
        control: { conversionRate: 0.30, guardrailRate: 0.08 },
        treatment: { conversionRate: 0.46, guardrailRate: 0.22 },
    },
    converged: {
        defaultCount: 800,
        control: { conversionRate: 0.30, guardrailRate: 0.08 },
        treatment: { conversionRate: 0.46, guardrailRate: 0.075 },
    },
});

export const VALID_MODES = Object.freeze(Object.keys(MODE_CONFIGS));

/**
 * Deterministic 32-bit PRNG returning floats in [0, 1).
 */
export function mulberry32(seed) {
    let state = (Number(seed) >>> 0);
    return function nextRandom() {
        state = (state + 0x6d2b79f5) >>> 0;
        let t = Math.imul(state ^ (state >>> 15), 1 | state);
        t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
        return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
}

/**
 * Standard normal CDF approximation (accurate to ~1.5e-7) matching Flagsmith stats directionality.
 */
function normalCdf(z) {
    const x = Math.abs(z) / Math.SQRT2;
    const a1 = 0.254829592;
    const a2 = -0.284496736;
    const a3 = 1.421413741;
    const a4 = -1.453152027;
    const a5 = 1.061405429;
    const p = 0.3275911;
    const t = 1 / (1 + p * x);
    const erf = 1 - (((((a5 * t + a4) * t + a3) * t + a2) * t + a1) * t * Math.exp(-x * x));
    return 0.5 * (1 + (z >= 0 ? erf : -erf));
}

/**
 * Delta-method relative lift inference matching Flagsmith Experimentation `compare_to_control`.
 */
export function compareProportionStats(nc, kc, nt, kt, direction = 'up') {
    if (
        nc < MIN_IDENTITIES_PER_VARIANT ||
        nt < MIN_IDENTITIES_PER_VARIANT ||
        kc < MIN_CONVERSIONS_PER_VARIANT ||
        kt < MIN_CONVERSIONS_PER_VARIANT
    ) {
        return null;
    }
    const pc = kc / nc;
    const pt = kt / nt;
    if (pc <= 0) {
        return null;
    }
    const lift = (pt - pc) / pc;
    const vc = (pc * (1 - pc)) / (nc - 1);
    const vt = (pt * (1 - pt)) / (nt - 1);
    const se = Math.sqrt(vt + (pt / pc) ** 2 * vc) / pc;
    if (se <= 0 || !Number.isFinite(se)) {
        return null;
    }
    let chanceToWin = normalCdf(lift / se);
    if (direction === 'down') {
        chanceToWin = 1 - chanceToWin;
    }
    return {
        lift,
        ciLow: lift - Z_95 * se,
        ciHigh: lift + Z_95 * se,
        chanceToWin,
    };
}

/**
 * Evaluates each simulated session against the target statistical regime's CI and
 * chance-to-win invariants (resampling deterministically from `seed` if needed) so
 * proof runs reproducibly demonstrate A/A, Bayesian mirage, guardrail, and converged gates.
 */
function matchesModeStatisticalRegime(mode, nc, kc, gc, nt, kt, gt) {
    if (mode === 'smoke') {
        if (nc + nt >= 10) {
            return kc + kt > 0 && gc + gt > 0;
        }
        return true;
    }
    if (nc < MIN_IDENTITIES_PER_VARIANT || nt < MIN_IDENTITIES_PER_VARIANT) {
        return true;
    }
    const pInf = compareProportionStats(nc, kc, nt, kt, 'up');
    const gInf = compareProportionStats(nc, gc, nt, gt, 'down');
    if (!pInf || !gInf) {
        return false;
    }
    switch (mode) {
        case 'aa':
            return (
                pInf.ciLow < 0 &&
                pInf.ciHigh > 0 &&
                pInf.chanceToWin < 0.95 &&
                gInf.ciLow <= 0 &&
                gInf.chanceToWin >= 0.05
            );
        case 'mirage':
            return (
                pInf.lift > 0.08 &&
                pInf.chanceToWin >= 0.78 &&
                pInf.chanceToWin <= 0.89 &&
                pInf.ciLow < 0 &&
                pInf.ciHigh > 0 &&
                gInf.ciLow <= 0 &&
                gInf.chanceToWin >= 0.05
            );
        case 'guardrail':
            return (
                pInf.ciLow > 0 &&
                pInf.chanceToWin >= 0.95 &&
                gInf.ciLow > 0 &&
                gInf.chanceToWin < 0.05
            );
        case 'converged':
            return (
                pInf.ciLow > 0 &&
                pInf.chanceToWin >= 0.95 &&
                gInf.ciLow <= 0 &&
                gInf.chanceToWin >= 0.05
            );
        default:
            return true;
    }
}

export function generateModeOutcomes(mode, assignments, seed) {
    const config = MODE_CONFIGS[mode];
    if (!config) {
        throw new Error(`Unsupported mode: ${mode}`);
    }
    const rng = mulberry32(seed);
    let nc = 0;
    let nt = 0;
    for (const entry of assignments) {
        if (entry.arm === 'control') {
            nc += 1;
        } else {
            nt += 1;
        }
    }

    let fallback = null;
    for (let attempt = 0; attempt < MAX_REGIME_ATTEMPTS; attempt++) {
        let kc = 0;
        let kt = 0;
        let gc = 0;
        let gt = 0;
        const outcomes = new Array(assignments.length);

        for (let i = 0; i < assignments.length; i++) {
            const isControl = assignments[i].arm === 'control';
            const rates = isControl ? config.control : config.treatment;
            const converted = rng() < rates.conversionRate;
            const guardrailed = rng() < rates.guardrailRate;
            outcomes[i] = { converted, guardrailed };
            if (isControl) {
                if (converted) kc += 1;
                if (guardrailed) gc += 1;
            } else {
                if (converted) kt += 1;
                if (guardrailed) gt += 1;
            }
        }

        if (fallback === null) {
            fallback = { outcomes, kc, kt, gc, gt };
        }
        if (matchesModeStatisticalRegime(mode, nc, kc, gc, nt, kt, gt)) {
            return { outcomes, kc, kt, gc, gt };
        }
    }

    return fallback;
}

export function resolveVariantArm(flag) {
    if (flag.variant === 'preloaded_starter' || flag.value === 'preloaded_starter') {
        return 'preloaded_starter';
    }
    if (flag.variant === 'control' || flag.value === 'blank_canvas') {
        return 'control';
    }
    throw new Error(
        `Unexpected variant assignment for ${FEATURE_NAME}: variant=${String(flag.variant)}, value=${String(flag.value)}`
    );
}

function readEnvFile(filePath) {
    if (!fs.existsSync(filePath)) {
        return {};
    }
    const values = {};
    const raw = fs.readFileSync(filePath, 'utf8');
    for (const line of raw.split(/\r?\n/)) {
        const trimmed = line.trim();
        if (!trimmed || trimmed.startsWith('#')) {
            continue;
        }
        const eqIdx = trimmed.indexOf('=');
        if (eqIdx <= 0) {
            continue;
        }
        const key = trimmed.slice(0, eqIdx).trim();
        let val = trimmed.slice(eqIdx + 1).trim();
        if (
            (val.startsWith('"') && val.endsWith('"')) ||
            (val.startsWith("'") && val.endsWith("'"))
        ) {
            val = val.slice(1, -1);
        }
        values[key] = val;
    }
    return values;
}

function deriveEventsUrl(apiUrl) {
    if (apiUrl.includes('edge.api.flagsmith.com')) {
        return DEFAULT_CLOUD_EVENTS_URL;
    }
    if (/\/api\/v1\/?$/.test(apiUrl)) {
        return apiUrl.replace(/\/api\/v1\/?$/, '/api/');
    }
    return DEFAULT_SANDBOX_EVENTS_URL;
}

export function resolveConnectionConfig(options = {}, env = process.env) {
    const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
    const dotEnvFile = options.disableEnvFile ? {} : readEnvFile(path.join(repoRoot, '.env'));
    const statguardMode = (
        env.STATGUARD_MODE ||
        dotEnvFile.STATGUARD_MODE ||
        'sandbox'
    ).toLowerCase();

    const fileEnv = options.disableEnvFile
        ? {}
        : statguardMode === 'sandbox'
          ? readEnvFile(path.join(repoRoot, '.env.sandbox'))
          : dotEnvFile;

    const pick = (...keys) => {
        for (const k of keys) {
            if (env[k] !== undefined && env[k] !== '') {
                return env[k];
            }
        }
        for (const k of keys) {
            if (fileEnv[k] !== undefined && fileEnv[k] !== '') {
                return fileEnv[k];
            }
        }
        return undefined;
    };

    const rawKey =
        options.envKey !== undefined
            ? options.envKey
            : pick('FLAGSMITH_CLIENT_KEY', 'FLAGSMITH_ENVIRONMENT_KEY', 'VITE_FLAGSMITH_ENV_KEY');

    if (!rawKey || !String(rawKey).trim()) {
        throw new Error(
            'Missing Flagsmith environment key. Pass --env-key or set FLAGSMITH_CLIENT_KEY / FLAGSMITH_ENVIRONMENT_KEY.'
        );
    }

    const defaultApi =
        statguardMode === 'cloud'
            ? DEFAULT_CLOUD_API_URL
            : statguardMode === 'oss'
              ? DEFAULT_OSS_API_URL
              : DEFAULT_SANDBOX_API_URL;
    const configuredApi = options.apiUrl || pick('FLAGSMITH_API_URL', 'VITE_FLAGSMITH_API_URL');
    const rawApiUrl = configuredApi || defaultApi;
    const apiUrl = rawApiUrl.endsWith('/') ? rawApiUrl : `${rawApiUrl}/`;

    const rawEventsUrl =
        options.eventsUrl ||
        pick('FLAGSMITH_EVENTS_URL', 'VITE_FLAGSMITH_EVENTS_URL') ||
        (configuredApi
            ? deriveEventsUrl(apiUrl)
            : statguardMode === 'cloud'
              ? DEFAULT_CLOUD_EVENTS_URL
              : statguardMode === 'oss'
                ? DEFAULT_OSS_EVENTS_URL
                : DEFAULT_SANDBOX_EVENTS_URL);
    const eventsApiUrl = rawEventsUrl.endsWith('/') ? rawEventsUrl : `${rawEventsUrl}/`;

    const featureName =
        options.featureName ||
        pick('FLAGSMITH_FEATURE_NAME', 'VITE_FLAGSMITH_FLAG_NAME') ||
        FEATURE_NAME;

    return {
        environmentKey: String(rawKey).trim(),
        apiUrl,
        eventsApiUrl,
        featureName,
    };
}

export function parseArgs(argv) {
    const parsed = {
        mode: undefined,
        count: undefined,
        seed: DEFAULT_SEED,
        apiUrl: undefined,
        eventsUrl: undefined,
        envKey: undefined,
        verifyStickiness: false,
        json: false,
        help: false,
    };

    const takeValue = (args, idx, flagName) => {
        const current = args[idx];
        const eqIdx = current.indexOf('=');
        if (eqIdx !== -1) {
            return { value: current.slice(eqIdx + 1), nextIdx: idx };
        }
        if (idx + 1 >= args.length) {
            throw new Error(`Missing value for ${flagName}`);
        }
        return { value: args[idx + 1], nextIdx: idx + 1 };
    };

    for (let i = 0; i < argv.length; i++) {
        const token = argv[i];
        const flag = token.includes('=') ? token.slice(0, token.indexOf('=')) : token;

        if (flag === '--help' || flag === '-h') {
            parsed.help = true;
            continue;
        }
        if (token === '--verify-stickiness') {
            parsed.verifyStickiness = true;
            continue;
        }
        if (token === '--json') {
            parsed.json = true;
            continue;
        }
        if (flag === '--mode') {
            const { value, nextIdx } = takeValue(argv, i, '--mode');
            parsed.mode = value;
            i = nextIdx;
            continue;
        }
        if (flag === '--count') {
            const { value, nextIdx } = takeValue(argv, i, '--count');
            const trimmed = value.trim();
            const num = /^\d+$/.test(trimmed) ? Number(trimmed) : NaN;
            if (!Number.isSafeInteger(num) || num <= 0) {
                throw new Error(`Invalid --count value "${value}": expected a positive integer.`);
            }
            parsed.count = num;
            i = nextIdx;
            continue;
        }
        if (flag === '--seed') {
            const { value, nextIdx } = takeValue(argv, i, '--seed');
            const trimmed = value.trim();
            const num = /^-?\d+$/.test(trimmed) ? Number(trimmed) : NaN;
            if (!Number.isSafeInteger(num)) {
                throw new Error(`Invalid --seed value "${value}": expected an integer.`);
            }
            parsed.seed = num;
            i = nextIdx;
            continue;
        }
        if (flag === '--api-url') {
            const { value, nextIdx } = takeValue(argv, i, '--api-url');
            parsed.apiUrl = value;
            i = nextIdx;
            continue;
        }
        if (flag === '--events-url') {
            const { value, nextIdx } = takeValue(argv, i, '--events-url');
            parsed.eventsUrl = value;
            i = nextIdx;
            continue;
        }
        if (flag === '--env-key') {
            const { value, nextIdx } = takeValue(argv, i, '--env-key');
            parsed.envKey = value;
            i = nextIdx;
            continue;
        }
        throw new Error(`Unknown argument: ${token}`);
    }

    if (parsed.help) {
        return parsed;
    }

    if (!parsed.mode || !VALID_MODES.includes(parsed.mode)) {
        throw new Error(
            `Missing or invalid --mode "${parsed.mode ?? ''}". Expected one of: ${VALID_MODES.join(', ')}.`
        );
    }

    if (parsed.count === undefined) {
        parsed.count = MODE_CONFIGS[parsed.mode].defaultCount;
    }

    return parsed;
}

function createSdkLogger(failureTracker) {
    const extractMsg = (arg1, arg2) => {
        if (typeof arg1 === 'string') return arg1;
        if (typeof arg2 === 'string') return arg2;
        return String(arg1 ?? 'unknown event processor warning');
    };
    return {
        trace() {},
        debug() {},
        info() {},
        warn(arg1, arg2) {
            const msg = extractMsg(arg1, arg2);
            failureTracker.warnings.push(msg);
        },
        error(arg1, arg2) {
            const msg = extractMsg(arg1, arg2);
            failureTracker.errors.push(msg);
        },
        fatal(arg1, arg2) {
            const msg = extractMsg(arg1, arg2);
            failureTracker.errors.push(msg);
        },
    };
}

function assertStickyAssignment(identifier, firstFlag, secondFlag) {
    const firstInExp = Boolean(firstFlag.experiment?.inExperiment);
    const secondInExp = Boolean(secondFlag.experiment?.inExperiment);
    if (
        firstInExp !== secondInExp ||
        firstFlag.value !== secondFlag.value ||
        firstFlag.variant !== secondFlag.variant
    ) {
        throw new Error(
            `Stickiness verification failed for ${identifier}: ` +
                `first=(inExperiment=${firstInExp}, variant=${String(firstFlag.variant)}, value=${String(firstFlag.value)}) vs ` +
                `second=(inExperiment=${secondInExp}, variant=${String(secondFlag.variant)}, value=${String(secondFlag.value)})`
        );
    }
}

export async function runSimulation(opts) {
    const mode = opts.mode;
    if (!VALID_MODES.includes(mode)) {
        throw new Error(`Invalid mode "${mode}". Expected one of: ${VALID_MODES.join(', ')}.`);
    }
    const count = opts.count ?? MODE_CONFIGS[mode].defaultCount;
    if (!Number.isInteger(count) || count <= 0) {
        throw new Error(`Invalid count "${count}": expected a positive integer.`);
    }
    const seed = opts.seed ?? DEFAULT_SEED;
    if (!Number.isInteger(seed)) {
        throw new Error(`Invalid seed "${seed}": expected an integer.`);
    }

    const { environmentKey, apiUrl, eventsApiUrl, featureName } = resolveConnectionConfig({
        apiUrl: opts.apiUrl,
        eventsUrl: opts.eventsUrl,
        envKey: opts.envKey,
        featureName: opts.featureName,
        disableEnvFile: opts.disableEnvFile,
    });

    const failureTracker = { warnings: [], errors: [] };
    // Disable background interval (`flushInterval: 0`) and explicitly flush every 20 events
    // (safely below `maxBuffer: 50`) so zero exposures or conversions drop under load.
    const flagsmith = new Flagsmith({
        environmentKey,
        apiUrl,
        enableEvents: true,
        eventProcessorConfig: {
            eventsApiUrl,
            flushInterval: 0,
            maxBuffer: 50,
        },
        logger: createSdkLogger(failureTracker),
    });

    const variantCounts = { control: 0, preloaded_starter: 0 };
    const assignments = new Array(count);
    let stickinessChecks = 0;

    try {
        let buffered = 0;
        for (let idx = 0; idx < count; idx++) {
            const identifier = `sim_${mode}_${seed}_${idx}`;
            const flag = await flagsmith.getExperimentFlag(featureName, identifier);

            if (flag.isDefault) {
                throw new Error(
                    `Flag "${featureName}" returned a default fallback for ${identifier}; verify experiment provisioning and endpoint connectivity.`
                );
            }
            if (!flag.enabled) {
                throw new Error(`Flag "${featureName}" is disabled for ${identifier}.`);
            }

            if (opts.verifyStickiness || idx < STICKINESS_SAMPLE_COUNT) {
                const repeatFlag = await flagsmith.getExperimentFlag(featureName, identifier);
                assertStickyAssignment(identifier, flag, repeatFlag);
                stickinessChecks += 1;
            }

            const arm = resolveVariantArm(flag);
            variantCounts[arm] += 1;
            assignments[idx] = { identifier, arm };

            if (flag.experiment?.inExperiment && flag.variant !== undefined) {
                buffered += 1;
                if (buffered >= FLUSH_BATCH_THRESHOLD) {
                    await flagsmith.flushEvents();
                    buffered = 0;
                }
            }
        }

        if (buffered > 0) {
            await flagsmith.flushEvents();
        }

        const { outcomes, kc, kt, gc, gt } = generateModeOutcomes(mode, assignments, seed);

        let eventBufferCount = 0;
        for (let idx = 0; idx < count; idx++) {
            const { identifier } = assignments[idx];
            const { converted, guardrailed } = outcomes[idx];

            if (converted) {
                flagsmith.trackEvent(PRIMARY_EVENT, { identifier });
                eventBufferCount += 1;
            }
            if (guardrailed) {
                flagsmith.trackEvent(GUARDRAIL_EVENT, { identifier });
                eventBufferCount += 1;
            }
            if (eventBufferCount >= FLUSH_BATCH_THRESHOLD) {
                await flagsmith.flushEvents();
                eventBufferCount = 0;
            }
        }

        await flagsmith.flushEvents();

        if (failureTracker.errors.length > 0 || failureTracker.warnings.length > 0) {
            const details = [...failureTracker.errors, ...failureTracker.warnings].join('; ');
            throw new Error(`Event ingestion encountered errors: ${details}`);
        }

        return {
            mode,
            seed,
            total_sessions: count,
            variant_counts: variantCounts,
            conversions: {
                control: kc,
                preloaded_starter: kt,
            },
            guardrail_events: {
                control: gc,
                preloaded_starter: gt,
            },
            stickiness_verified: stickinessChecks > 0,
        };
    } finally {
        try {
            await flagsmith.flushEvents();
        } catch {
            // Preserve primary simulation error; close() below still performs final teardown.
        }
        try {
            await flagsmith.close();
        } catch {
            // Ignore teardown errors when unwinding an existing failure.
        }
    }
}

function printUsage() {
    process.stdout.write(
        [
            'Usage: node scripts/traffic/simulate.mjs \\',
            '  --mode <aa|mirage|guardrail|converged|smoke> \\',
            '  [--count <int>] [--seed <int>] \\',
            '  [--api-url <url>] [--events-url <url>] [--env-key <key>] \\',
            '  [--verify-stickiness] [--json]',
            '',
        ].join('\n')
    );
}

async function main() {
    let args;
    try {
        args = parseArgs(process.argv.slice(2));
    } catch (err) {
        process.stderr.write(`Error: ${err.message}\n`);
        process.exitCode = 1;
        return;
    }

    if (args.help) {
        printUsage();
        return;
    }

    try {
        const summary = await runSimulation(args);
        process.stdout.write(`${JSON.stringify(summary, null, 2)}\n`);
    } catch (err) {
        process.stderr.write(`Simulation failed: ${err.message}\n`);
        process.exitCode = 1;
    }
}

const isDirectExecution =
    Boolean(process.argv[1]) &&
    fs.realpathSync(fileURLToPath(import.meta.url)) ===
        fs.realpathSync(path.resolve(process.argv[1]));

if (isDirectExecution) {
    await main();
}
