# Agent SDK

The buyer side: a minimal Python client that turns any agent into an x402
payer. It handles the full protocol loop automatically — call, get the 402
challenge, sign the payment proof, retry with `Authorization: x402 <proof>`,
return the paid data.

## Usage

```python
from sdk.client import X402Client

with X402Client(base_url="http://localhost:8088", recipient="0x...") as client:
    price = client.get_paid("/v1/price", params={"symbol": "ETH", "tier": "standard"})
    print(price)
```

## What It Does

1. Calls the endpoint (no payment header)
2. Server returns `402 Payment Required` with a challenge
3. Client signs a proof (HMAC in simulation mode; EIP-3009 in production)
4. Retries with `Authorization: x402 <proof>`
5. Returns the paid response

## See Also

- `examples/agent_demo.py` — end-to-end demo against a live gateway
