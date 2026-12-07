/**
 * Read-only ERC-20 balances over JSON-RPC — the same instrument as `sdk/wallet.py`.
 *
 * No key, no signing, no state: two `eth_call`s and one `eth_chainId`. Two refusals are
 * deliberate, because both failure modes look like a healthy wallet:
 *
 *  - an RPC that fails, errors, or returns something that is not a hex quantity throws.
 *    It never returns 0. "I could not read your balance" and "your balance is zero" lead
 *    to opposite decisions.
 *  - a chain id that does not match the configured network throws before any balance is
 *    read: a balance read on the wrong chain is a number that looks correct and is not.
 */
import type { ArcNetwork } from "./networks.js";

export const BALANCE_OF_SELECTOR = "0x70a08231"; // balanceOf(address)

export type FetchLike = (url: string, init?: RequestInit) => Promise<Response>;

export class WalletReadError extends Error {}

const ADDRESS_RE = /^0x[0-9a-fA-F]{40}$/;
const HEX_QUANTITY_RE = /^0x[0-9a-fA-F]+$/;

export function isAddress(value: unknown): value is string {
  return typeof value === "string" && ADDRESS_RE.test(value);
}

function padded(address: string): string {
  if (!isAddress(address)) {
    throw new Error(`address must be a 0x-prefixed 40-hex string, got ${JSON.stringify(address)}`);
  }
  return address.slice(2).toLowerCase().padStart(64, "0");
}

function parseHexQuantity(value: unknown, what: string): bigint {
  if (typeof value !== "string" || !HEX_QUANTITY_RE.test(value)) {
    throw new WalletReadError(`${what} returned ${JSON.stringify(value)}, which is not a hex quantity`);
  }
  return BigInt(value);
}

export class Erc20Reader {
  private chainChecked = false;

  constructor(
    readonly owner: string,
    readonly network: ArcNetwork,
    private readonly http: FetchLike,
    readonly rpcUrl: string = network.rpcUrl,
  ) {
    if (!isAddress(owner)) {
      throw new Error(`owner must be a 0x-prefixed 40-hex address, got ${JSON.stringify(owner)}`);
    }
  }

  usdcBalance(): Promise<bigint> {
    return this.balance("USDC");
  }

  eurcBalance(): Promise<bigint> {
    return this.balance("EURC");
  }

  async balance(token: "USDC" | "EURC"): Promise<bigint> {
    const address = token === "USDC" ? this.network.usdc : this.network.eurc;
    return this.callUint(address, BALANCE_OF_SELECTOR + padded(this.owner));
  }

  private async ensureChain(): Promise<void> {
    if (this.chainChecked) return;
    const raw = await this.rpc("eth_chainId", []);
    const actual = parseHexQuantity(raw, "eth_chainId");
    if (actual !== BigInt(this.network.chainId)) {
      throw new WalletReadError(
        `RPC answered chain id ${actual}, but this reader is configured for ` +
          `${this.network.name} (chain ${this.network.chainId})`,
      );
    }
    this.chainChecked = true;
  }

  private async callUint(to: string, data: string): Promise<bigint> {
    await this.ensureChain();
    const raw = await this.rpc("eth_call", [{ to, data }, "latest"]);
    if (typeof raw !== "string" || !raw.startsWith("0x")) {
      throw new WalletReadError(`eth_call returned ${JSON.stringify(raw)}, expected a hex string`);
    }
    if (raw.length === 2) {
      // Some nodes answer "0x" when a call returns nothing (wrong address, or a contract
      // that is not ERC-20). That is unknown, not zero.
      throw new WalletReadError("eth_call returned an empty result; cannot read the balance");
    }
    const value = parseHexQuantity(raw, "eth_call");
    if (value >= 1n << 256n) {
      throw new WalletReadError(`eth_call returned more than uint256: ${raw}`);
    }
    return value;
  }

  private async rpc(method: string, params: unknown[]): Promise<unknown> {
    let response: Response;
    try {
      response = await this.http(this.rpcUrl, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }),
      });
    } catch (error) {
      // No URL and no chained error: an RPC URL can carry a key in its path.
      const name = error instanceof Error ? error.name : "Error";
      throw new WalletReadError(`RPC transport failed for ${method}: ${name}`);
    }
    if (response.status !== 200) {
      throw new WalletReadError(`RPC answered HTTP ${response.status} for ${method}`);
    }
    let body: unknown;
    try {
      body = await response.json();
    } catch {
      throw new WalletReadError(`RPC answered non-JSON for ${method}`);
    }
    if (typeof body !== "object" || body === null) {
      throw new WalletReadError(`RPC answered a non-object for ${method}`);
    }
    const envelope = body as { error?: unknown; result?: unknown };
    if (envelope.error) {
      const detail =
        typeof envelope.error === "object"
          ? JSON.stringify(envelope.error)
          : String(envelope.error);
      throw new WalletReadError(`RPC error for ${method}: ${detail}`);
    }
    if (!("result" in envelope)) {
      throw new WalletReadError(`RPC response for ${method} carried no result`);
    }
    return envelope.result;
  }
}
