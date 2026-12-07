/**
 * Arc network registry — the same two entries the Python SDK carries.
 *
 * Values are Circle's published ones (docs.arc.io, checked against the live RPCs on
 * 2026-12-07). The unit trap is recorded here because it costs money if forgotten: on Arc
 * the native USDC gas token uses 18 decimals while the USDC ERC-20 interface uses 6.
 * Every amount in this example is ERC-20 base units (6 dp).
 */
export interface ArcNetwork {
  readonly name: string;
  readonly chainId: number;
  readonly rpcUrl: string;
  readonly usdc: string;
  readonly eurc: string;
  readonly usdcDecimals: number;
  readonly eurcDecimals: number;
  readonly mainnet: boolean;
}

export const ARC_MAINNET: ArcNetwork = {
  name: "arc-mainnet",
  chainId: 5042,
  rpcUrl: "https://rpc.mainnet.arc.io",
  usdc: "0x3600000000000000000000000000000000000000",
  eurc: "0xbEf5f6d51CB62b58e6A8f77868681825C6fe21c1",
  usdcDecimals: 6,
  eurcDecimals: 6,
  mainnet: true,
};

export const ARC_TESTNET: ArcNetwork = {
  name: "arc-testnet",
  chainId: 5042002,
  rpcUrl: "https://rpc.testnet.arc.io",
  usdc: "0x3600000000000000000000000000000000000000",
  eurc: "0x89B50855Aa3bE2F677cD6303Cec089B5F319D72a",
  usdcDecimals: 6,
  eurcDecimals: 6,
  mainnet: false,
};

export const NETWORKS: Readonly<Record<string, ArcNetwork>> = {
  "arc-mainnet": ARC_MAINNET,
  "arc-testnet": ARC_TESTNET,
};

export function networkByName(name: string): ArcNetwork {
  const network = NETWORKS[name.trim().toLowerCase()];
  if (!network) {
    throw new Error(
      `unknown Arc network ${JSON.stringify(name)}; known: ${Object.keys(NETWORKS).join(", ")}`,
    );
  }
  return network;
}
