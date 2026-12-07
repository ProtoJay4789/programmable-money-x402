/**
 * The x402 buyer loop in TypeScript: call -> 402 -> proof -> retry.
 *
 * Mirrors `sdk/client.py`: the proof is the same HMAC a simulation-mode gateway verifies,
 * and the funding check sits where the SDK puts it — between reading the challenge and
 * signing it, through the `onCheck` callback, which is REQUIRED here so no caller can
 * believe a preflight happened when none was asked for.
 *
 * Known limit, stated because a client cannot fix it alone: there is no request-level
 * idempotency key. Every attempt mints a fresh nonce, so a retry after an ambiguous
 * response can present a second proof for the same invoice. That is only safe while
 * nothing settles (this example's proofs are HMAC, not on-chain authorizations); with a
 * real facilitator, dedupe belongs on the server and the caller needs a stable key.
 */
import { createHmac, randomUUID } from "node:crypto";
import type { FetchLike } from "./balance.js";
import { fromBaseUnits, positiveBaseUnits } from "./money.js";
import type { ArcNetwork } from "./networks.js";
import { NETWORKS } from "./networks.js";

export interface Challenge {
  readonly amountBaseUnits: bigint;
  readonly amountText: string;
  readonly network: ArcNetwork;
  readonly reference: string;
  readonly expiresAt: number;
  readonly raw: unknown;
}

/**
 * The server answered 402 to a request that ALREADY carried a proof.
 *
 * That is not "no proof was sent" — it is "the proof was refused". Whether anything
 * settled is unknown from here, so the caller must not blind-retry: check with the seller
 * (reference, nonce) before sending another proof.
 */
export class PaymentRequiredError extends Error {
  constructor(
    readonly challenge: unknown,
    readonly refusal: string = "the server refused the proof",
  ) {
    super(`402 Payment Required after the proof was sent (${refusal})`);
  }
}

/** A measured shortfall, in base units, on one network. Nothing was paid. */
export class InsufficientUsdcError extends Error {
  constructor(
    readonly challenge: Challenge,
    readonly required: bigint,
    readonly available: bigint,
  ) {
    super("402 Payment Required - insufficient USDC");
  }

  get shortfall(): bigint {
    return this.required - this.available;
  }
}

/** A challenge this client refuses to reason about. Not a shortfall, not a payment. */
export class ChallengeError extends Error {}

export function parseChallenge(body: unknown): Challenge {
  if (typeof body !== "object" || body === null) {
    throw new ChallengeError("the 402 body is not an object");
  }
  const payment = (body as { payment?: unknown }).payment;
  if (typeof payment !== "object" || payment === null) {
    throw new ChallengeError("the 402 carries no payment object");
  }
  const fields = payment as Record<string, unknown>;

  const token = typeof fields.token === "string" ? fields.token : "USDC";
  if (token.toUpperCase() !== "USDC") {
    throw new ChallengeError(`the challenge asks for ${token}; this example only measures USDC`);
  }

  // Resolve the network from whatever the challenge names, and refuse an unknown one:
  // reading a balance on some chain a server described is a number that looks right.
  let network: ArcNetwork | undefined;
  if (typeof fields.chain === "string" && fields.chain.trim() !== "") {
    network = NETWORKS[fields.chain.trim().toLowerCase()];
    if (!network) throw new ChallengeError(`the challenge names an unknown network ${fields.chain}`);
  }
  if (typeof fields.chain_id === "number") {
    const byChainId = Object.values(NETWORKS).find((entry) => entry.chainId === fields.chain_id);
    if (!byChainId) throw new ChallengeError(`the challenge names an unknown chain id ${fields.chain_id}`);
    if (network && byChainId.name !== network.name) {
      throw new ChallengeError(
        `the challenge names two different chains: ${network.name} and ${byChainId.name}`,
      );
    }
    network = byChainId;
  }
  if (!network) {
    throw new ChallengeError("the challenge names no network this example knows");
  }

  // A challenge that declares other decimals cannot be compared to a 6-dp balance.
  const decimals = fields.decimals;
  if (decimals !== undefined) {
    if (typeof decimals !== "number" || !Number.isInteger(decimals)) {
      throw new ChallengeError(`the challenge's decimals field is not an int: ${String(decimals)}`);
    }
    if (decimals !== network.usdcDecimals) {
      throw new ChallengeError(
        `the challenge declares ${decimals} decimals but USDC on ${network.name} has ${network.usdcDecimals}`,
      );
    }
  }

  const amountText = typeof fields.amount === "string" ? fields.amount : String(fields.amount ?? "");
  const amountBaseUnits = positiveBaseUnits(amountText, network.usdcDecimals, "payment.amount");

  return {
    amountBaseUnits,
    amountText: fromBaseUnits(amountBaseUnits, network.usdcDecimals),
    network,
    reference: typeof fields.reference === "string" ? fields.reference : "",
    expiresAt: typeof fields.validBefore === "number" ? fields.validBefore : 0,
    raw: body,
  };
}

/** The simulation-mode proof the gateway verifies (HMAC-SHA256 over five fields). */
export function signProof(
  secret: string,
  amount: string,
  recipient: string,
  nonce: string,
  validAfter: number,
  validBefore: number,
): string {
  const message = `${amount}:${recipient}:${nonce}:${validAfter}:${validBefore}`;
  return createHmac("sha256", secret).update(message).digest("hex");
}

export interface BuyerOptions {
  readonly baseUrl: string;
  readonly path: string;
  readonly recipient: string;
  readonly gatewaySecret: string;
  readonly network: ArcNetwork;
  readonly http: FetchLike;
}

export interface BuyerResult {
  readonly status: number;
  readonly body: unknown;
  /** True when the server demanded payment before it answered. */
  readonly paid: boolean;
}

/**
 * One `getPaid` attempt. `onChallenge` runs BEFORE any proof is signed — that is where
 * the funding check belongs, and it can throw to stop the payment.
 */
export async function getPaid(
  options: BuyerOptions,
  onCheck: (challenge: Challenge) => Promise<void>,
): Promise<BuyerResult> {
  const url = `${options.baseUrl.replace(/\/+$/, "")}${options.path}`;
  let first: Response;
  try {
    first = await options.http(url, { method: "GET", headers: { accept: "application/json" } });
  } catch (error) {
    // Name the endpoint: "fetch failed" alone sends the reader looking in the wrong place.
    const name = error instanceof Error ? error.message : String(error);
    throw new Error(`could not reach the gateway at ${url}: ${name}`);
  }
  if (first.status !== 402) {
    if (first.status !== 200) {
      throw new Error(`unexpected HTTP ${first.status} from ${url}`);
    }
    return { status: first.status, body: await first.json(), paid: false };
  }

  const challenge = parseChallenge(await first.json());
  // The challenge decides the chain, not the caller's config: a client configured for one
  // network that signs a proof for another has measured the wrong balance somewhere.
  if (challenge.network.name !== options.network.name) {
    throw new ChallengeError(
      `the challenge is for ${challenge.network.name} but this client is configured for ` +
        `${options.network.name}; refusing to sign a proof across chains`,
    );
  }
  await onCheck(challenge); // may throw InsufficientUsdcError — no proof is sent then

  const now = Math.floor(Date.now() / 1000);
  const validAfter = now;
  const validBefore = now + 1800;
  const nonce = randomUUID();
  const proof = {
    chain: challenge.network.name,
    token: "USDC",
    amount: challenge.amountText,
    recipient: options.recipient,
    validAfter,
    validBefore,
    nonce,
    signature: signProof(
      options.gatewaySecret,
      challenge.amountText,
      options.recipient,
      nonce,
      validAfter,
      validBefore,
    ),
  };

  const retry = await options.http(url, {
    method: "GET",
    headers: {
      accept: "application/json",
      authorization: `x402 ${JSON.stringify(proof)}`,
    },
  });
  if (retry.status === 402) {
    throw new PaymentRequiredError(await retry.json(), "the seller rejected the proof");
  }
  if (retry.status !== 200) {
    // Do NOT read this as "nothing happened": the proof was sent, so settlement may have
    // occurred even though the response was not a success.
    throw new Error(
      `paid request answered HTTP ${retry.status}; the proof WAS sent, so check whether ` +
        `it settled (reference ${challenge.reference || "none"}) before retrying`,
    );
  }
  return { status: retry.status, body: await retry.json(), paid: true };
}
