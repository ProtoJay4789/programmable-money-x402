/**
 * Runnable demo: a buyer hits a 402, finds out it is short on USDC, is shown a Peach
 * EURC -> USDC funding quote, funds the wallet, and retries over the SAME client.
 *
 *     npm run demo                 # mock gateway + chain + aggregator, no keys, no network
 *     npm run demo:stale           # the same flow, but quoted an hour ago
 *     npm run demo -- --quote-error    # the aggregator refuses; the shortfall still reports
 *
 *     npm run demo:live            # real gateway / RPC / Peach, from the env vars in README.md
 *
 * What this example does NOT do, by construction: it never approves, signs or broadcasts
 * a swap, and it never treats a funding quote as a payment. It displays the quote; the
 * buyer funds the wallet with their own tooling; then it re-reads the balance and retries.
 */
import { Erc20Reader } from "./balance.js";
import type { FetchLike } from "./balance.js";
import { createMockWorld } from "./mock.js";
import { fromBaseUnits, toBaseUnits } from "./money.js";
import type { ArcNetwork } from "./networks.js";
import { networkByName } from "./networks.js";
import {
  PeachQuoteError,
  derivedExpiryPassed,
  peachConfigFromEnv,
  quoteEurcToUsdc,
  refetchBeforeUse,
  reviewLines,
  type PeachQuote,
} from "./peach.js";
import { FIXTURE_PAYER } from "./peach-fixture.js";
import { InsufficientUsdcError, PaymentRequiredError, getPaid, type Challenge } from "./x402.js";

interface Options {
  readonly mock: boolean;
  readonly staleQuote: boolean;
  readonly peachFailure: "api" | "http" | undefined;
  readonly hashOnly: boolean;
  readonly waitSeconds: number | undefined;
}

function parseArgs(argv: string[]): Options {
  const options = { mock: false, staleQuote: false, hashOnly: false } as {
    mock: boolean;
    staleQuote: boolean;
    peachFailure: "api" | "http" | undefined;
    hashOnly: boolean;
    waitSeconds: number | undefined;
  };
  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    if (arg === "--mock") options.mock = true;
    else if (arg === "--stale-quote") options.staleQuote = true;
    else if (arg === "--hash-only") options.hashOnly = true;
    else if (arg === "--quote-error") options.peachFailure = "api";
    else if (arg === "--quote-http-error") options.peachFailure = "http";
    else if (arg === "--wait") {
      const value = Number(argv[index + 1]);
      if (!Number.isFinite(value) || value <= 0) throw new Error("--wait needs a positive number of seconds");
      options.waitSeconds = value;
      index += 1;
    } else if (arg === "--help" || arg === "-h") {
      printUsage();
      process.exit(0);
    } else {
      throw new Error(`unknown argument ${arg} (try --help)`);
    }
  }
  return options;
}

function printUsage(): void {
  process.stdout.write(
    [
      "usage: npm run demo -- [--mock] [--stale-quote] [--wait SECONDS] [--help]",
      "",
      "  --mock              fake gateway, chain and aggregator; no keys, no network (default env-free)",
      "  --stale-quote       (mock) quote the aggregator an hour in the past",
      "  --quote-error       (mock) make the aggregator refuse the pair (code 5010)",
      "  --quote-http-error  (mock) make the aggregator answer HTTP 502 with a non-JSON body",
      "  --wait SECONDS      (live) poll the balance this long after printing the quote",
      "",
      "Environment (live only): X402_GATEWAY_URL, X402_PATH, X402_RECIPIENT,",
      "X402_GATEWAY_SECRET, ARC_NETWORK, ARC_RPC_URL, PAYER_ADDRESS, EURC_AMOUNT,",
      "PEACH_ARC_BASE_URL, PEACH_API_KEY, PEACH_TIMEOUT_SECONDS. See README.md.",
      "",
    ].join("\n"),
  );
}

interface Config {
  readonly gatewayUrl: string;
  readonly path: string;
  readonly recipient: string;
  readonly gatewaySecret: string;
  readonly network: ArcNetwork;
  readonly rpcUrl: string;
  readonly payer: string;
  readonly eurcAmount: bigint;
  readonly http: FetchLike;
}

function requiredEnv(name: string): string {
  const value = process.env[name]?.trim();
  if (!value) {
    throw new Error(
      `${name} is required in live mode. Run with --mock for a no-credentials walkthrough, ` +
        `or see README.md for the env vars.`,
    );
  }
  return value;
}

function buildConfig(options: Options, http: FetchLike): Config {
  if (options.mock) {
    const network = networkByName(process.env.ARC_NETWORK ?? "arc-mainnet");
    return {
      gatewayUrl: "https://gw.mock",
      path: "/v1/price",
      recipient: "0x0000000000000000000000000000000000000001",
      gatewaySecret: "dev-secret-change-in-production",
      network,
      rpcUrl: network.rpcUrl,
      payer: FIXTURE_PAYER,
      eurcAmount: 25_000_000n,
      http,
    };
  }
  const network = networkByName(requiredEnv("ARC_NETWORK"));
  return {
    gatewayUrl: process.env.X402_GATEWAY_URL?.trim() || "http://localhost:8088",
    path: process.env.X402_PATH?.trim() || "/v1/price",
    recipient: requiredEnv("X402_RECIPIENT"),
    // Required, never defaulted: a public default secret would sign real looking proofs
    // with a credential anyone can read. For the local simulation gateway set it to
    // "dev-secret-change-in-production" yourself — the point is that the choice is yours.
    gatewaySecret: requiredEnv("X402_GATEWAY_SECRET"),
    network,
    rpcUrl: process.env.ARC_RPC_URL?.trim() || network.rpcUrl,
    payer: requiredEnv("PAYER_ADDRESS"),
    eurcAmount: toBaseUnits(process.env.EURC_AMOUNT?.trim() || "25", network.eurcDecimals),
    http,
  };
}

const fmt = (units: bigint, decimals = 6): string => fromBaseUnits(units, decimals);

function stage(title: string): void {
  process.stdout.write(`\n=== ${title}\n`);
}

function line(label: string, value: string): void {
  process.stdout.write(`  ${label.padEnd(24, ".")} ${value}\n`);
}

interface PreflightOutcome {
  readonly shortfall?: InsufficientUsdcError;
  readonly quote?: PeachQuote;
  readonly quoteError?: string;
}

async function main(): Promise<number> {
  const options = parseArgs(process.argv.slice(2));
  // No silent fallback: `--mock` is the only way to get the fake world. A live run that is
  // missing its env vars must fail loudly rather than quietly demo itself on mocks.
  const effective = options;
  const mock = options.mock;
  const world = mock
    ? createMockWorld({
        gatewayUrl: "https://gw.mock",
        path: "/v1/price",
        network: networkByName(process.env.ARC_NETWORK ?? "arc-mainnet"),
        challengeAmount: "0.01",
        staleQuote: options.staleQuote,
        peachFailure: options.peachFailure,
      })
    : undefined;
  const http: FetchLike = world?.http ?? ((url, init) => fetch(url, init));
  const config = buildConfig(effective, http);
  const reader = new Erc20Reader(config.payer, config.network, http, config.rpcUrl);
  const peachConfig = mock
    ? { ...peachConfigFromEnv({}), baseUrl: "https://api.peach.ag/arc", apiKey: undefined }
    : peachConfigFromEnv();

  process.stdout.write(
    [
      "x402 buyer demo — funding quote before payment",
      `  mode              : ${mock ? "mock (no keys, no network)" : "live"}`,
      `  network           : ${config.network.name} (chain ${config.network.chainId})`,
      `  gateway           : ${config.gatewayUrl}${config.path}`,
      `  payer             : ${config.payer}`,
      `  fixed EURC input  : ${fmt(config.eurcAmount, config.network.eurcDecimals)} EURC`,
    ].join("\n") + "\n",
  );

  let quote: PeachQuote | undefined;
  let quoteError: string | undefined;

  // --- stage 1: call the paid endpoint; the preflight runs before any proof is signed ---
  stage("stage 1 — GET the paid endpoint (expect 402, then a measured check)");
  let outcome: PreflightOutcome = {};
  try {
    const result = await getPaid(
      {
        baseUrl: config.gatewayUrl,
        path: config.path,
        recipient: config.recipient,
        gatewaySecret: config.gatewaySecret,
        network: config.network,
        http,
      },
      async (challenge: Challenge) => {
        const available = await reader.usdcBalance();
        line("402 asks for", `${fmt(challenge.amountBaseUnits)} USDC on ${challenge.network.name}`);
        line("wallet holds", `${fmt(available)} USDC`);
        if (available >= challenge.amountBaseUnits) {
          line("preflight", "sufficient — paying");
          return;
        }
        const shortfall = new InsufficientUsdcError(challenge, challenge.amountBaseUnits, available);
        line("preflight", `SHORT by ${fmt(shortfall.shortfall)} USDC — no proof will be sent`);

        let eurc = 0n;
        try {
          eurc = await reader.eurcBalance();
          line("wallet holds", `${fmt(eurc, config.network.eurcDecimals)} EURC`);
        } catch (error) {
          // "Could not read EURC" is reported as its own state, never as "no EURC" and
          // never as "no provider configured": the reason must survive to stage 2.
          const reason = error instanceof Error ? error.message : String(error);
          line("EURC read failed", reason);
          quoteError = `could not read the EURC balance, so no quote was requested: ${reason}`;
          eurc = -1n;
        }
        if (eurc === 0n) {
          quoteError = "wallet holds no EURC to fund from";
          throw new InsufficientUsdcError(challenge, challenge.amountBaseUnits, available);
        }
        if (eurc > 0n) {
          try {
            quote = await quoteEurcToUsdc(
              http,
              peachConfig,
              config.network,
              config.eurcAmount,
              config.payer,
            );
          } catch (error) {
            // A quote failing is a shortfall with a reason, never a payment.
            quoteError =
              error instanceof PeachQuoteError
                ? `${error.name}: ${error.message}`
                : String(error);
          }
        }
        throw new InsufficientUsdcError(challenge, challenge.amountBaseUnits, available);
      },
    );
    stage("paid");
    line("response", JSON.stringify(result.body));
    return 0;
  } catch (error) {
    if (error instanceof InsufficientUsdcError) {
      outcome = { shortfall: error, quote, quoteError };
    } else if (error instanceof PaymentRequiredError) {
      // The proof was SENT and refused. Whether it settled is not knowable from here, so
      // this exits instead of retrying: a loop here is how an invoice gets paid twice.
      process.stderr.write(`${error.message}\n`);
      process.stderr.write(
        "check with the seller whether that invoice settled before trying again — this run will not.\n",
      );
      return 1;
    } else {
      process.stderr.write(`failed: ${error instanceof Error ? error.message : String(error)}\n`);
      return 1;
    }
  }

  const shortfall = outcome.shortfall;
  if (!shortfall) return 1;

  // --- stage 2: show the quote. Nothing is executed here. ---
  stage("stage 2 — funding quote for review (read-only; nothing is signed, approved or sent)");
  if (outcome.quote) {
    for (const reviewLine of reviewLines(
      outcome.quote,
      config.network,
      shortfall.required,
      shortfall.available,
    )) {
      process.stdout.write(`  ${reviewLine}\n`);
    }
    if (derivedExpiryPassed(outcome.quote)) {
      process.stdout.write(
        "  WARNING: this quote is past its DERIVED expiry. Re-quote before doing anything with it.\n",
      );
    } else if (refetchBeforeUse(outcome.quote)) {
      process.stdout.write(
        "  WARNING: this quote is near its derived expiry. Re-fetch it before relying on it.\n",
      );
    } else {
      process.stdout.write(
        "  Note: the derived expiry is an estimate. The deadline signed into tx.data is the\n" +
          "  authoritative one and this example does not decode it — verify it before executing.\n",
      );
    }
  } else {
    line("no quote", outcome.quoteError ?? "no provider configured");
    process.stdout.write(
      "  The shortfall is real and measured; there is simply no quote to show. Nothing was paid.\n",
    );
  }

  // --- stage 3: the buyer funds the wallet, then the same flow retries ---
  stage("stage 3 — fund the wallet, then retry the SAME flow");
  if (outcome.quote && (derivedExpiryPassed(outcome.quote) || refetchBeforeUse(outcome.quote))) {
    // A stale quote is displayed and then STOPPED, never carried into a funding step:
    // the whole point of showing the expiry is that nobody executes past it.
    process.stdout.write(
      "  stopping: this quote is past its expiry. Re-run to fetch a fresh one.\n" +
        "  Nothing was paid, nothing was swapped.\n",
    );
    return 2;
  }
  if (mock) {
    if (!outcome.quote) {
      process.stdout.write(
        "  mock: no quote is available, so this run stops here. Nothing was paid, nothing was swapped.\n",
      );
      return 2;
    }
    const target = shortfall.required;
    const topUp = target - (world?.usdcBalance() ?? 0n);
    if (topUp > 0n) {
      process.stdout.write(
        `  mock: simulating an EXTERNAL funding event of ${fmt(topUp)} USDC ` +
          `(the buyer's own wallet does this; the SDK never does)\n`,
      );
      world?.fundUsdc(topUp);
    }
  } else {
    process.stdout.write(
      [
        "  Execute the prepared plan above with your own wallet if you accept the quote,",
        "  or fund the payer address by any other means. This example will not do it for you.",
        `  payer: ${config.payer}`,
      ].join("\n") + "\n",
    );
    const deadline = options.waitSeconds ? Date.now() + options.waitSeconds * 1000 : Date.now();
    let balance = await reader.usdcBalance();
    while (balance < shortfall.required && Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 2000));
      balance = await reader.usdcBalance();
    }
    if (balance < shortfall.required) {
      line("balance now", `${fmt(balance)} USDC — still short`);
      process.stdout.write("  fund the wallet, then run this again. Nothing was paid.\n");
      return 2;
    }
    line("balance now", `${fmt(balance)} USDC — funded`);
  }

  // --- stage 4: retry with a fresh proof. The preflight re-reads the balance. ---
  stage("stage 4 — retry (fresh challenge, fresh proof, fresh balance read)");
  try {
    const result = await getPaid(
      {
        baseUrl: config.gatewayUrl,
        path: config.path,
        recipient: config.recipient,
        gatewaySecret: config.gatewaySecret,
        network: config.network,
        http,
      },
      async (challenge: Challenge) => {
        const available = await reader.usdcBalance();
        line("wallet holds", `${fmt(available)} USDC`);
        if (available < challenge.amountBaseUnits) {
          throw new InsufficientUsdcError(challenge, challenge.amountBaseUnits, available);
        }
        line("preflight", "sufficient — paying");
      },
    );
    stage("paid");
    line("response", JSON.stringify(result.body));
    line("quote used", "none — a funded wallet needs no funding quote");
    return 0;
  } catch (error) {
    if (error instanceof InsufficientUsdcError) {
      line("still short", `${fmt(error.shortfall)} USDC`);
      return 2;
    }
    process.stderr.write(`failed: ${error instanceof Error ? error.message : String(error)}\n`);
    return 1;
  }
}

main().then(
  (code) => process.exit(code),
  (error) => {
    process.stderr.write(`${error instanceof Error ? error.message : String(error)}\n`);
    process.exit(1);
  },
);
