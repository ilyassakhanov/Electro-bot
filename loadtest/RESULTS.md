# Load test results, 2026-12-24

These numbers were measured on the code and chart from before `main` was merged, and the load test has not been rerun since.

**Setup:** temporary EKS cluster (Kubernetes 1.36, 2 x `m7i-flex.large`), chart resource limits, one bot and one Selenium pod. Telegram and PRE were mocks, so real PRE response times and Telegram rate limits are not included. The bot ran this branch's code, not the published image.

All 1,194 messages were answered. No error replies, restarts or out-of-memory kills.

| Scenario | Messages | p50 | p95 | Max | Replies/s |
|---|---|---|---|---|---|
| Cached, 1 msg/s | 15 | 1.0 s | 2.0 s | 2.0 s | 1.0 |
| Cached, 5 msg/s | 75 | 1.4 s | 2.8 s | 2.8 s | 5.0 |
| Cached, 20 msg/s | 300 | 1.6 s | 2.9 s | 3.0 s | 19.5 |
| Cached, 50 msg/s | 750 | 5.7 s | 9.6 s | 10.1 s | 30.7 |
| Empty cache, single message (3 runs) | 3 | 14.0 to 14.9 s | | | |
| Empty cache, 50 at once | 50 | 14.8 s | 14.9 s | 15.0 s | 3.3 |

The smoke test (1 message, empty cache) took 15.6 s.

| Parallel browser sessions | Finished after |
|---|---|
| 1 | 15.6 s |
| 2 | 14.7, 29.0 s |
| 4 | 14.6, 29.7, 44.9, 59.5 s |

| Peak memory | Used | Limit |
|---|---|---|
| Bot | 44 MiB | 256 MiB |
| Selenium | 786 MiB | 1024 MiB |

## What it means
- **Cached replies top out at about 31 per second.** At 50 msg/s a backlog builds, though every message was still answered. The likely main cause is `poll_interval=3` with at most 100 updates per poll (about 33 per second). The bot was also CPU-throttled for about 3 s in that run, so its 250m limit may contribute.
- **One scrape blocks every user for about 15 s.** The scrape runs inside the async handler. In the burst, 50 messages waited for one scrape and were then answered from the cache.
- **Selenium is short of CPU.** It was throttled in every scrape at its 400m limit.
- **Scrapes run one at a time.** The Selenium image allows one session, so each extra one adds about 15 s.

## Known issue
If a scrape fails, `driver.quit()` is skipped and the browser session stays open until Selenium's 5-minute idle timeout. With one session allowed, the next uncached `/times` can hang behind it. This was seen on the live bot, when the page had no hours to read.

## Suggested changes, not made or tested
1. Close the browser in a `finally` block.
2. Run the scrape in a worker thread, with a lock so that only one runs at a time.
3. Raise Selenium's CPU limit, then rerun the empty-cache scenarios.
4. Lower `poll_interval` if faster cached replies matter.
