# Dashboard / Playground

A lightweight browser playground for the x402 flow on Arc. Serves as both a
demo for judges and a dev tool for testing the gateway.

## Quick Start

```bash
cd dashboard
python3 -m http.server 8090   # serves the static playground
# gateway should be running on :8088 (see ../gateway/README.md)
```

Then open http://localhost:8090.

## What's Included

- `index.html` — single-page playground: pick a tier, hit the gateway,
  see the 402 challenge → payment → response flow live
- Shows the `Authorization: x402 <proof>` header being generated

## Production Dashboard (planned)

- Wallet management for the recipient (Arc)
- Transaction history / revenue
- Tier configuration UI
