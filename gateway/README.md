# x402 Gateway — Arc Testnet

The seller side: a FastAPI middleware stack that implements the x402 protocol
(HTTP 402 Payment Required → EIP-3009 proof → verified response) on Arc
testnet (chain ID 5042002), where USDC is the native gas token.

## Features

- **3 pricing tiers**: Micro ($0.001), Standard ($0.01), Premium ($0.05)
- **x402 one-shot**: 402 challenge → proof verification → paid response
- **Tab streaming** (Dexter-compatible): per-chunk billing via `X-Tab-Voucher`
  header for SSE-style streams
- **Simulation mode**: `/v1/simulate-pay` and `/v1/simulate-tab-voucher`
  generate valid proofs without real USDC
- **HMAC proof verification**: time-bound, tamper-proof (simulation; EIP-3009
  in production)
- **OpenAPI spec** at `/openapi.json` for agent discovery

## Run

```bash
cd gateway
pip install -e ".[test]"
cp .env.example .env   # set RECIPIENT_ADDRESS to your Arc wallet
python3 -m src.gateway # or: uvicorn src.gateway:app --port 8088
```

## Endpoints

| Endpoint | Method | Payment | Description |
|----------|--------|---------|-------------|
| `/v1/health` | GET | No | Health check |
| `/v1/price?symbol=ETH&tier=standard` | GET | 402 | Token price |
| `/v1/analyze?address=0x...&tier=standard` | GET | 402 | Wallet analysis |
| `/v1/stream?topic=market&tier=standard` | GET | 402 | Streaming data (tab) |
| `/v1/simulate-pay` | POST | No | Generate test proof |
| `/v1/simulate-tab-voucher` | POST | No | Generate tab voucher |
| `/v1/verify` | POST | No | Verify a proof |
| `/openapi.json` | GET | No | OpenAPI spec |

## Test

```bash
cd gateway && python3 -m pytest tests/ -v   # 57 tests
```

## Env

| Var | Default | Purpose |
|-----|---------|---------|
| `ARC_RPC_URL` | `https://rpc.testnet.arc.network` | Arc testnet RPC |
| `ARC_CHAIN_ID` | `5042002` | Arc testnet chain ID |
| `RECIPIENT_ADDRESS` | *(required)* | Your Arc wallet (USDC destination) |
| `GATEWAY_SECRET` | dev default | HMAC signing (simulation) |
| `PORT` | `8088` | Server port |
