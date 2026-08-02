# Agent Integration

How an autonomous agent uses this stack:

```python
# 1. Agent discovers a paid endpoint (OpenAPI or a2a discovery)
# 2. Agent calls it — gets 402 Payment Required
# 3. Agent settles in USDC on Arc (native gas = USDC, sub-second finality)
# 4. Agent retries with proof and gets the data
```

No API keys. No signups. No human in the loop. That's programmable money for
the agent economy.

See `examples/agent_demo.py` for the working demo.
