# DeepSeek AI trader (simulated)

Paper-trading only. No exchange keys, no real orders.
Market data: OKX public API. Decisions: DeepSeek API every 3 minutes.

Required Railway variables:
- DEEPSEEK_API_KEY (set in Railway Variables, never commit)

Optional:
- STATE_PATH (default /data/state.json when a volume is mounted at /data)
- DEEPSEEK_MODEL (default deepseek-flash)
- PORT (Railway provides it; /health and /status return JSON)

Mount a Railway volume at /data so state.json survives redeploys.
On first boot with no state file, seed_state.json is copied to STATE_PATH.
