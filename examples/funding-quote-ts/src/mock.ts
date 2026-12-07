/**
 * The mock world: a gateway, a chain and a Peach aggregator, all in memory.
 *
 * `--mock` exists so the example is runnable with no wallet, no key, no RPC and no
 * network. Everything above this file is the real code path — this file only replaces the
 * three remote ends, the same way `httpx.MockTransport` replaces them in the Python tests.
 */
import type { FetchLike } from "./balance.js";
import type { ArcNetwork } from "./networks.js";
import { peachFixture } from "./peach-fixture.js";

export interface MockWorld {
  readonly http: FetchLike;
  /** Simulate an EXTERNAL funding event. The SDK never does this, and neither does it. */
  fundUsdc(baseUnits: bigint): void;
  readonly usdcBalance: () => bigint;
  readonly calls: { readonly url: string; readonly method: string }[];
}

export interface MockOptions {
  readonly gatewayUrl: string;
  readonly path: string;
  readonly network: ArcNetwork;
  readonly challengeAmount: string;
  /** Quote the fixture as already expired, to show what a stale quote looks like. */
  readonly staleQuote?: boolean;
  readonly usdc?: bigint;
  readonly eurc?: bigint;
  /** Make the aggregator refuse, to show a quote error degrade to a plain shortfall. */
  readonly peachFailure?: "api" | "http" | undefined;
}

export function createMockWorld(options: MockOptions): MockWorld {
  let usdc = options.usdc ?? 0n;
  let eurc = options.eurc ?? 25_000_000n;
  const calls: { url: string; method: string }[] = [];
  const peachBase = "https://api.peach.ag/arc";
  const rpcUrl = "https://rpc.mainnet.arc.io";

  const json = (status: number, body: unknown): Response =>
    new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

  const http: FetchLike = async (url, init) => {
    const method = (init?.method ?? "GET").toUpperCase();
    calls.push({ url, method });
    const uri = new URL(url);

    // --- the gateway ---
    if (url.startsWith(options.gatewayUrl)) {
      const authorized = /^x402 /.test(new Headers(init?.headers).get("authorization") ?? "");
      if (authorized) return json(200, { paid: true, symbol: "ETH", price_usd: "3412.55" });
      const now = Math.floor(Date.now() / 1000);
      return json(402, {
        version: "x402-v1",
        payment: {
          chain: options.network.name,
          chain_id: options.network.chainId,
          token: "USDC",
          amount: options.challengeAmount,
          recipient: "0x0000000000000000000000000000000000000001",
          validAfter: now,
          validBefore: now + 1800,
          reference: "mock-ref-1",
          tier: "standard",
        },
        instructions: "pay USDC on Arc to continue",
      });
    }

    // --- the chain ---
    if (url === rpcUrl) {
      const payload = JSON.parse(String(init?.body ?? "{}")) as {
        method?: string;
        params?: { to?: string; data?: string }[];
      };
      if (payload.method === "eth_chainId") {
        return json(200, { jsonrpc: "2.0", id: 1, result: `0x${options.network.chainId.toString(16)}` });
      }
      if (payload.method === "eth_call") {
        const to = payload.params?.[0]?.to?.toLowerCase();
        if (to === options.network.usdc.toLowerCase()) {
          return json(200, { jsonrpc: "2.0", id: 1, result: `0x${usdc.toString(16).padStart(64, "0")}` });
        }
        if (to === options.network.eurc.toLowerCase()) {
          return json(200, { jsonrpc: "2.0", id: 1, result: `0x${eurc.toString(16).padStart(64, "0")}` });
        }
        return json(200, { jsonrpc: "2.0", id: 1, error: { code: -32602, message: "unknown token" } });
      }
      return json(200, { jsonrpc: "2.0", id: 1, error: { code: -32601, message: "method not found" } });
    }

    // --- the Peach aggregator ---
    if (url.startsWith(peachBase)) {
      if (options.peachFailure === "http") {
        return new Response("<html>bad gateway</html>", { status: 502 });
      }
      if (options.peachFailure === "api") {
        return json(200, { code: 5010, msg: "no route for this size" });
      }
      const amountIn = BigInt(uri.searchParams.get("amount") ?? "0");
      const staleMs = options.staleQuote ? 3_600_000 : 0;
      return json(200, peachFixture(amountIn, Date.now() - staleMs));
    }

    throw new Error(`mock: no route for ${method} ${url}`);
  };

  return {
    http,
    fundUsdc: (baseUnits: bigint) => {
      usdc += baseUnits;
    },
    usdcBalance: () => usdc,
    calls,
  };
}
