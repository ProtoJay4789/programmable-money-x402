# programmable-money-x402

> **Encode Club Programmable Money Hackathon** — Circle × Arc  
> *Making AI agents pay for APIs the same way browsers pay for websites.*

## The Problem

AI agents need to pay for API access, compute, and data — but there's no standard way to do it programmatically. Every integration is a manual API key, a subscription, or a custom payment flow. 

The x402 standard (HTTP 402 Payment Required) solves this: an API returns 402 with payment requirements, the agent pays in USDC, and access is granted — no API keys, no signups.

But x402 needs a settlement layer. Circle provides that.

## What We're Building

A **full-stack x402 payment gateway** that bridges Circle's USDC infrastructure with the HTTP 402 standard:

- **Circle settlement backend** — USDC transfers, balance checks, and programmable wallet integration
- **x402 middleware** — drops into any API, handles the 402 → payment → access flow automatically
- **Agent SDK** — let AI agents pay for any x402-enabled API in one function call
- **Playground dashboard** — see transactions, manage wallets, test endpoints

## Architecture

```
Agent / Client → HTTP Request → API Server (with x402 middleware)
                                         ↓
                                  HTTP 402 Payment Required
                                         ↓
Agent pays USDC → Circle Settlement Layer → Payment Verified
                                         ↓
                              API returns 200 with access granted
```

## Why This Matters

Agents are consuming more APIs every day. The API key model doesn't scale — it's manual, per-provider, and can't do micropayments. x402 + Circle makes payments as programmable as the agents themselves.

## Track Focus

- **Circle Track** — USDC programmable payments, wallet infrastructure
- **Arc Track** — agent-native payment flows, AI economy

## Status

✅ Checkpoint 1 — Project created, team assembled, idea defined  
⬜ Architecture & middleware design  
⬜ Circle API integration  
⬜ x402 gateway implementation  
⬜ Agent SDK  
⬜ Dashboard & demo  
⬜ Submission & demo video  

## Team

**Jordan Jones** — builder, GenTech Labs
