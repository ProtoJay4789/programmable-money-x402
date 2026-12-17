/**
 * Peach Arc aggregator: EURC -> USDC funding quote. READ ONLY.
 *
 * One `GET {base}/router/swap`. This module builds the query, refuses a payload it cannot
 * fully trust, and returns a review object. It does not approve, sign or broadcast
 * anything — the provider returns an UNSIGNED transaction plan and settlement is the
 * caller's own business, which is exactly the boundary the Python adapter draws too.
 *
 * Field names and the request shape mirror `sdk/peach_funding_quote.py` so the two stay
 * one integration rather than two dialects of it.
 */
import type { FetchLike } from "./balance.js";
import { fromBaseUnits } from "./money.js";
import type { ArcNetwork } from "./networks.js";

export const DEFAULT_BASE_URL = "https://api.peach.ag/arc";
/** The same API version the Python adapter sends (`sdk/peach_funding_quote.py`). */
export const API_VERSION = "1001500";

/** The provider's own clock-skew band: a quote inside it is treated as expired. */
export const EXPIRY_SKEW_SECONDS = 30;

/** The provider's tolerance for a quote_ts in the future (same value the Python adapter uses). */
export const MAX_CLOCK_SKEW_SECONDS = 15;

/** The longest deadline we will ask for: a longer one is a caller mistake, not a quote. */
export const MAX_DEADLINE_SECONDS = 3_600;

export interface PeachConfig {
  readonly baseUrl: string;
  readonly apiKey?: string;
  readonly timeoutSeconds: number;
  readonly slippageBps: number;
  readonly deadlineSeconds: number;
}

export function peachConfigFromEnv(env: NodeJS.ProcessEnv = process.env): PeachConfig {
  const timeoutRaw = env.PEACH_TIMEOUT_SECONDS?.trim();
  const timeoutSeconds = timeoutRaw ? Number(timeoutRaw) : 8;
  if (!Number.isFinite(timeoutSeconds) || timeoutSeconds <= 0) {
    throw new Error(`PEACH_TIMEOUT_SECONDS is not a positive number: ${timeoutRaw}`);
  }
  const config: PeachConfig = {
    baseUrl: env.PEACH_ARC_BASE_URL?.trim() || DEFAULT_BASE_URL,
    apiKey: env.PEACH_API_KEY?.trim() || undefined,
    timeoutSeconds,
    slippageBps: 50,
    deadlineSeconds: 120,
  };
  assertConfig(config);
  return config;
}

/**
 * Refuse a configuration that would silently weaken a money check.
 *
 * A `slippageBps` above 10,000 makes the slippage-protected minimum negative, which would
 * let any positive `amount_out_min` through the gate below — a guard that passes because
 * its own arithmetic went negative is worse than no guard.
 */
export function assertConfig(config: PeachConfig): void {
  if (typeof config.baseUrl !== "string" || !/^https?:\/\//.test(config.baseUrl)) {
    throw new PeachQuoteError(`baseUrl must be an http(s) URL, got ${JSON.stringify(config.baseUrl)}`);
  }
  if (!Number.isInteger(config.slippageBps) || config.slippageBps < 0 || config.slippageBps > 9_999) {
    throw new PeachQuoteError(`slippageBps must be an integer in 0..9999, got ${config.slippageBps}`);
  }
  if (
    !Number.isInteger(config.deadlineSeconds) ||
    config.deadlineSeconds < 1 ||
    config.deadlineSeconds > MAX_DEADLINE_SECONDS
  ) {
    throw new PeachQuoteError(
      `deadlineSeconds must be an integer in 1..${MAX_DEADLINE_SECONDS}, got ${config.deadlineSeconds}`,
    );
  }
  if (typeof config.timeoutSeconds !== "number" || !Number.isFinite(config.timeoutSeconds) || config.timeoutSeconds <= 0) {
    throw new PeachQuoteError(`timeoutSeconds must be a positive number, got ${String(config.timeoutSeconds)}`);
  }
}

export class PeachQuoteError extends Error {}

export interface PeachFees {
  readonly customFeeBps: bigint;
  readonly customFeeAmount: bigint;
  readonly integratorFeeAmount: bigint;
  readonly protocolFeeAmount: bigint;
  readonly totalFeeAmount: bigint;
}

export interface PeachQuote {
  readonly quoteId: string;
  readonly quoteTsMs: number;
  readonly amountIn: bigint;
  readonly amountOutGross: bigint;
  readonly expectAmountOut: bigint;
  /** The plan's `tx.amount_out_min`, as returned. NOT decoded from `tx.data`, so it is
   * the provider's stated floor, not a verified guarantee about what the plan enforces. */
  readonly minAmountOut: bigint;
  readonly fees: PeachFees;
  readonly executionRouter: string;
  readonly planHash: string;
  readonly txTo: string;
  readonly txData: string;
  readonly deadlineSeconds: number;
  /**
   * `quote_ts` + the deadline **we requested**. This is a DERIVED estimate, not the
   * deadline signed into `tx.data` — which this example does not decode. It can therefore
   * be LATER than the signed deadline if the provider shortened it. Nothing here may claim
   * a plan is still executable; `signedDeadlineDecoded` is always false.
   */
  readonly expiresAtUnix: number;
  /** Always false: the signed deadline inside `tx.data` is not decoded by this example. */
  readonly signedDeadlineDecoded: false;
  readonly requestParams: Readonly<Record<string, string>>;
  readonly raw: unknown;
}

/**
 * Has the DERIVED expiry passed? True means "the estimate says the quote is old".
 *
 * False does NOT mean the quote is live: the authoritative deadline is signed into
 * `tx.data` and is not decoded here. Only the executing wallet can confirm it.
 */
export function derivedExpiryPassed(quote: PeachQuote, now: Date = new Date()): boolean {
  return now.getTime() >= quote.expiresAtUnix * 1000;
}

/**
 * Heuristic for "fetch it again": fires EXPIRY_SKEW_SECONDS before the DERIVED expiry.
 *
 * The early firing is a margin against clock skew, not a guarantee. A quote that this
 * returns false for can still carry a signed deadline that has already passed.
 */
export function refetchBeforeUse(quote: PeachQuote, now: Date = new Date()): boolean {
  return now.getTime() >= (quote.expiresAtUnix - EXPIRY_SKEW_SECONDS) * 1000;
}

function requireString(data: Record<string, unknown>, key: string, path: string): string {
  const value = data[key];
  if (typeof value !== "string" || value === "") {
    throw new PeachQuoteError(`${path}.${key} is missing or empty`);
  }
  return value;
}

function requireAmount(data: Record<string, unknown>, key: string, path: string): bigint {
  const value = data[key];
  if (typeof value === "bigint") {
    if (value < 0n) throw new PeachQuoteError(`${path}.${key} is negative: ${value}`);
    return value;
  }
  if (typeof value === "number") {
    // The API sends small integers (quote_ts, bps) as JSON numbers. A token amount that
    // arrived as a number is fine only while it is exactly representable — past 2^53 a
    // float cannot hold it, and a rounded amount is a wrong amount.
    if (!Number.isSafeInteger(value) || value < 0) {
      throw new PeachQuoteError(
        `${path}.${key} is not a safe non-negative integer: ${String(value)}`,
      );
    }
    return BigInt(value);
  }
  if (typeof value === "string" && /^\d+$/.test(value.trim())) {
    return BigInt(value.trim());
  }
  throw new PeachQuoteError(`${path}.${key} is not a base-unit integer: ${JSON.stringify(value)}`);
}

function requireRecord(value: unknown, path: string): Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new PeachQuoteError(`${path} is missing or not an object`);
  }
  return value as Record<string, unknown>;
}

/**
 * Fetch and validate ONE quote for a fixed EURC input.
 *
 * `amountInBaseUnits` is the caller's chosen input, never derived from a shortfall: that
 * would mean assuming a rate and deciding how much of their EURC to spend for them.
 */
export async function quoteEurcToUsdc(
  http: FetchLike,
  config: PeachConfig,
  network: ArcNetwork,
  amountInBaseUnits: bigint,
  payer: string,
  now: Date = new Date(),
): Promise<PeachQuote> {
  assertConfig(config);
  if (!network.mainnet) {
    // Stated, not silently attempted: Peach quotes Arc mainnet only.
    throw new PeachQuoteError(`Peach quotes Arc mainnet only; this network is ${network.name}`);
  }
  const params: Record<string, string> = {
    from: network.eurc,
    target: network.usdc,
    amount: amountInBaseUnits.toString(),
    executor: payer,
    payer,
    recipient: payer,
    by_amount_in: "true",
    v: API_VERSION,
    slippage_bps: String(config.slippageBps),
    deadline_secs: String(config.deadlineSeconds),
  };
  if (config.apiKey) params.apikey = config.apiKey;

  const url = new URL(`${config.baseUrl.replace(/\/+$/, "")}/router/swap`);
  for (const [key, value] of Object.entries(params)) url.searchParams.set(key, value);

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), config.timeoutSeconds * 1000);
  let response: Response;
  try {
    response = await http(url.toString(), {
      method: "GET",
      headers: { accept: "application/json", "cache-control": "no-store" },
      signal: controller.signal,
    });
  } catch (error) {
    const name = error instanceof Error ? error.name : "Error";
    throw new PeachQuoteError(`Peach quote request failed before a response: ${name}`);
  } finally {
    clearTimeout(timer);
  }

  let body: unknown;
  try {
    body = await response.json();
  } catch {
    throw new PeachQuoteError(`Peach answered HTTP ${response.status} with a non-JSON body`);
  }
  const envelope = requireRecord(body, "envelope");
  const code = envelope.code;
  if (typeof code !== "number") {
    throw new PeachQuoteError(`Peach envelope has no numeric code: ${JSON.stringify(code)}`);
  }
  if (code !== 200) {
    const msg = typeof envelope.msg === "string" ? envelope.msg : "no message";
    throw new PeachQuoteError(
      `Peach refused the quote: ${msg} (code ${code}, http ${response.status})`,
    );
  }
  if (response.status < 200 || response.status >= 300) {
    throw new PeachQuoteError(`Peach answered HTTP ${response.status} with code 200`);
  }

  const data = requireRecord(envelope.data, "data");
  const quoteId = requireString(data, "quote_id", "data");
  if (!/^0x[0-9a-fA-F]{64}$/.test(quoteId)) {
    throw new PeachQuoteError(`data.quote_id is not a 32-byte hex string: ${quoteId}`);
  }
  const quoteTs = requireAmount(data, "quote_ts", "data");
  // The provider's contract says milliseconds. Anything below this ceiling is a SECONDS
  // value being passed off as milliseconds, and treating it as ms would put the quote
  // ~50,000 years in the past — an expiry check that silently always says "expired".
  // The ceiling is deliberately the 1e11 boundary: every seconds timestamp ever issued is
  // below it (1e11 s is year 5138) and every millisecond timestamp since 1973 is above it,
  // so the only ambiguous range is 1973..2001, which no quote can come from.
  const SECONDS_TIMESTAMP_CEILING = 100_000_000_000n;
  if (quoteTs < SECONDS_TIMESTAMP_CEILING) {
    throw new PeachQuoteError(
      `data.quote_ts is seconds-scale, not the documented Unix milliseconds: ${quoteTs}`,
    );
  }
  // ...and a FUTURE timestamp is the opposite danger: a quote dated a year ahead would
  // look live for a year. The provider's own tolerance is minutes, not months.
  const latestAllowedMs = BigInt(now.getTime() + MAX_CLOCK_SKEW_SECONDS * 1000);
  if (quoteTs > latestAllowedMs) {
    throw new PeachQuoteError(
      `data.quote_ts is more than ${MAX_CLOCK_SKEW_SECONDS}s in the future: ${quoteTs}`,
    );
  }
  if (quoteTs > BigInt(Number.MAX_SAFE_INTEGER)) {
    throw new PeachQuoteError(`data.quote_ts is beyond what a JS number can hold exactly: ${quoteTs}`);
  }

  const amountIn = requireAmount(data, "amount_in", "data");
  if (amountIn !== amountInBaseUnits) {
    // The provider quoting a different size than we asked for is a mismatch, not a quote.
    throw new PeachQuoteError(
      `provider quoted amount_in=${amountIn}, request was ${amountInBaseUnits}`,
    );
  }
  const amountOutGross = requireAmount(data, "amount_out", "data");
  const expectAmountOut = requireAmount(data, "expect_amount_out", "data");
  if (amountOutGross < expectAmountOut) {
    throw new PeachQuoteError("data.expect_amount_out exceeds the pre-fee amount_out");
  }
  const contracts = requireRecord(data.contracts, "data.contracts");
  const executionRouter = requireString(contracts, "execution_router", "data.contracts");
  const tx = requireRecord(data.tx, "data.tx");
  const txTo = requireString(tx, "to", "data.tx");
  if (txTo.toLowerCase() !== executionRouter.toLowerCase()) {
    throw new PeachQuoteError("data.tx.to does not match contracts.execution_router");
  }
  const txData = requireString(tx, "data", "data.tx");
  if (!/^0x([0-9a-fA-F]{2})*$/.test(txData)) {
    throw new PeachQuoteError("data.tx.data is not byte-aligned hex");
  }
  const minAmountOut = requireAmount(tx, "amount_out_min", "data.tx");
  if (minAmountOut <= 0n) {
    throw new PeachQuoteError("data.tx.amount_out_min is zero; a quote with no minimum is not acceptable");
  }
  if (minAmountOut > expectAmountOut) {
    throw new PeachQuoteError("data.tx.amount_out_min exceeds expect_amount_out");
  }
  // The minimum must be at least what the documented formula protects at our slippage.
  const protectedMin =
    (expectAmountOut * BigInt(10_000 - config.slippageBps)) / BigInt(10_000);
  if (minAmountOut < protectedMin) {
    throw new PeachQuoteError(
      `data.tx.amount_out_min ${minAmountOut} is below the ${config.slippageBps} bps ` +
        `slippage-protected minimum ${protectedMin}`,
    );
  }

  const payerQuoted = requireString(data, "payer", "data");
  const executor = requireString(data, "executor", "data");
  if (payerQuoted.toLowerCase() !== executor.toLowerCase()) {
    throw new PeachQuoteError("payer != executor: this is not a Direct swap that can be executed as prepared");
  }
  if (executor.toLowerCase() !== payer.toLowerCase()) {
    throw new PeachQuoteError(
      `provider quoted executor ${executor}, we asked for ${payer}`,
    );
  }

  const customFeeBps = requireAmount(data, "custom_fee_bps", "data");
  const customFeeAmount = requireAmount(data, "custom_fee_amount", "data");
  const planHash = requireString(data, "plan_hash", "data");
  if (!/^0x[0-9a-fA-F]{64}$/.test(planHash)) {
    throw new PeachQuoteError(`data.plan_hash is not a 32-byte hex string: ${planHash}`);
  }

  return {
    quoteId,
    quoteTsMs: Number(quoteTs),
    amountIn,
    amountOutGross,
    expectAmountOut,
    minAmountOut,
    fees: {
      customFeeBps,
      customFeeAmount,
      integratorFeeAmount: requireAmount(data, "integrator_fee_amount", "data"),
      protocolFeeAmount: requireAmount(data, "protocol_fee_amount", "data"),
      totalFeeAmount: amountOutGross - expectAmountOut,
    },
    executionRouter,
    planHash,
    txTo,
    txData,
    deadlineSeconds: config.deadlineSeconds,
    // DERIVED estimate (quote_ts + the deadline WE requested), never the signed deadline:
    // the authoritative deadline lives inside tx.data, which this example does not decode,
    // so it can be EARLIER than this number. `signedDeadlineDecoded: false` says so in the
    // object itself, and nothing in this file claims a plan is still executable.
    expiresAtUnix: Number(quoteTs / 1000n) + config.deadlineSeconds,
    signedDeadlineDecoded: false,
    // The API key is never stored on the review object.
    requestParams: Object.fromEntries(Object.entries(params).filter(([key]) => key !== "apikey")),
    raw: data,
  };
}

/** Labelled review lines: what a human reads before deciding anything. */
export function reviewLines(
  quote: PeachQuote,
  network: ArcNetwork,
  requiredBaseUnits: bigint,
  availableBaseUnits: bigint,
  now: Date = new Date(),
): string[] {
  const dp = network.usdcDecimals;
  // Judged on the minimum in the RETURNED tx plan (`tx.amount_out_min`), never the expected
  // output — the worst case the provider wrote down. This example does NOT decode tx.data,
  // so it cannot prove that number is the one the plan will enforce: the line below says
  // "at the quoted minimum", not "guaranteed", and claims nothing about executability.
  const coversAtMinimum = availableBaseUnits + quote.minAmountOut >= requiredBaseUnits;
  const expired = derivedExpiryPassed(quote, now);
  const stale = !expired && refetchBeforeUse(quote, now);
  // Coverage arithmetic is only meaningful for a quote that may still be executed. Claiming
  // "yes" next to an expired quote is exactly the sentence that gets someone to act on it,
  // and claiming it for a live-looking quote would outrun what this example verified: the
  // signed deadline is NOT decoded, so coverage is stated as arithmetic, not as permission.
  const coverage = expired
    ? "UNKNOWN - this quote has passed its derived expiry; re-quote, then judge coverage"
    : stale
      ? "UNKNOWN - this quote is inside the clock-skew band; re-fetch, then judge coverage"
      : coversAtMinimum
        ? "yes at the quoted minimum (tx.amount_out_min) - neither tx.data nor the signed deadline is decoded here, so re-check both before executing"
        : "NO - the fixed input is too small";
  return [
    `provider: peach`,
    `quote id: ${quote.quoteId}`,
    `network: ${network.name} (chain ${network.chainId})`,
    `EURC in: ${fromBaseUnits(quote.amountIn, network.eurcDecimals)} (${quote.amountIn} base units)`,
    `USDC out: ${fromBaseUnits(quote.expectAmountOut, dp)} expected, ` +
      `${fromBaseUnits(quote.minAmountOut, dp)} minimum`,
    `fees: ${fromBaseUnits(quote.fees.totalFeeAmount, dp)} USDC ` +
      `(custom ${quote.fees.customFeeAmount} base units @ ${quote.fees.customFeeBps} bps)`,
    `derived expiry: ${new Date(quote.expiresAtUnix * 1000).toISOString()} (unix ${quote.expiresAtUnix}) ` +
      `- quote_ts + the deadline we requested, NOT the signed deadline` +
      `${expired ? "  [PAST]" : stale ? "  [near - re-fetch advised]" : ""}`,
    `covers shortfall at the returned tx plan's minimum: ${coverage}`,
    `plan: prepared and UNSIGNED by the provider (${quote.txTo}, ${quote.txData.length / 2 - 1} bytes); ` +
      `execute it with your own wallet`,
  ];
}
