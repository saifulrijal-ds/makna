A web button that starts a sync of minutes runs it in a thread of its own behind a lock taken without waiting, and the request only waits for it up to a limit, so a slow sync never holds the page and a second click never starts a second sync.

- `CatalogAdmin` (WP-19C) starts the work with `_OneAtATime.start`: `Lock.acquire(blocking=False)` or `CONFLICT`, then a daemon thread that releases the lock **before** it sets the result of a `concurrent.futures.Future`. A caller that has the result can therefore start the next sync at once, and a test that waits for the result never meets a stale 409.
- The future is marked running (`set_running_or_notify_cancel`) when it is made, so nobody can cancel it: a closed browser tab ends the request, never the sync.
- The web handler waits with `concurrent.futures.wait([future], timeout)` in `anyio.to_thread`; past the limit it answers 202 and leaves the thread alone. `asyncio.wrap_future` was not used: a future that nobody awaits at the end logs "exception was never retrieved".
- The advisory locks (a catalog sync's own, the definition store's) keep two processes apart; the lock in the process only keeps two clicks apart and gives the clear message.
- Tests make the limit small (`operations.SYNC_WAIT_SECONDS`) and the sync slow with an `Event` inside a patched connector, so no production code sleeps.
