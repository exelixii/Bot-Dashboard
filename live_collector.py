"""Run alongside BotDashboard. The scheduled five-minute job remains the only file writer."""
import logging
from logging.handlers import RotatingFileHandler
import time

import dashboard_collector as collector
from firebase_publisher import Publisher, credentials_path


def refresh_local(cfg, previous, now):
    """Refresh the local ledger between external account checks without mutating the last send."""
    baseline = collector.load_baseline()
    if baseline["btc"]["at"] != previous["baseline"]["btc"]:
        raise ValueError("Baseline changed, waiting for the full refresh")
    btc = collector.btc_section(cfg, baseline["btc"]["at"], now)
    collector.apply_adjust(btc, (baseline.get("adjust") or {}).get("btc", 0), baseline["btc"]["at"], now)
    bots = dict(previous["bots"], btc=dict({k: v for k, v in btc.items() if not k.startswith("_")}, ok=True))
    errors = {k: v for k, v in previous["errors"].items() if k != "btc"}
    return dict(previous, generated=round(now), bots=bots, errors=errors,
                total=collector.aggregate_totals(bots))


def run():
    publisher = Publisher()
    settled = {}
    previous = None
    next_full = clear_cache = 0
    failures = 0
    while True:
        started = time.monotonic()
        now = time.time()
        try:
            cfg = collector.load_config()
            if started >= clear_cache:
                settled.clear()
                clear_cache = started + 300
            if (previous is None or started >= next_full or
                    cfg.get("mirror_enabled", False) != ("mirror" in previous["bots"]) or
                    now - previous["accountsChecked"] >= 30 or
                    collector.cycle_start(now) != collector.cycle_start(previous["accountsChecked"])):
                snapshot = collector.build(cfg, now, live_cache=settled)
                snapshot["accountsChecked"] = round(now)
                next_full = started + 30
            else:
                snapshot = refresh_local(cfg, previous, now)
            publisher.publish(snapshot, cfg["passphrase"])
            previous = snapshot
            failures = 0
            logging.info("published in %.1fs, sources with errors: %s", time.monotonic() - started,
                         ",".join(snapshot["errors"]) or "none")
        except Exception as exc:
            # Never write request URLs, tokens, API responses, or balances to the log.
            logging.warning("refresh failed (%s)", type(exc).__name__)
            failures += 1
            previous = None
        delay = min(120, 15 * 2 ** min(failures, 3))
        time.sleep(max(1, started + delay - time.monotonic()))


if __name__ == "__main__":
    log = credentials_path().with_name("live.log")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        handlers=[RotatingFileHandler(log, maxBytes=512000, backupCount=2)])
    run()
