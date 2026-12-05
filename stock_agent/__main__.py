import asyncio
import fcntl
import signal

from stock_agent.config import Config, Settings, SettingsError, load_settings
from stock_agent.logging_setup import configure_logging
from stock_agent.scheduler import StockAgentScheduler


def _shutdown_exit_code(scheduler: object) -> int | None:
    """Commit C: a broker that could not write or read back the durable HOLD its close
    needed exits with its typed code (IBKR: 75), so the unit and the operator see it.
    Brokers without a shutdown outcome (Alpaca) are unchanged; IBKR is imported only
    when the broker reports one."""
    outcome = getattr(getattr(scheduler, "broker", None), "shutdown_outcome", None)
    if outcome is None:
        return None
    from stock_agent.ibkr.client import HELD_WRITE_FAILED_EXIT, SHUTDOWN_HELD_WRITE_FAILED

    return HELD_WRITE_FAILED_EXIT if outcome == SHUTDOWN_HELD_WRITE_FAILED else None


async def _serve(config: Config | Settings) -> int | None:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with (config.DATA_DIR / "agent.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SystemExit("Another stock-agent process holds the state directory lock") from exc
        scheduler = StockAgentScheduler(config)
        loop = asyncio.get_running_loop()
        signals = (signal.SIGTERM, signal.SIGINT)
        for signum in signals:
            loop.add_signal_handler(signum, scheduler.shutdown)
        try:
            await scheduler.run()
        finally:
            for signum in signals:
                loop.remove_signal_handler(signum)
    return _shutdown_exit_code(scheduler)


def main() -> None:
    try:
        settings = load_settings(load_dotenv_file=True, require_runtime_secrets=True, warn_retired=True)
    except SettingsError as exc:
        raise SystemExit(str(exc)) from None
    configure_logging(settings)
    runtime_config = Config.from_settings(settings)
    code = asyncio.run(_serve(runtime_config))
    if code is not None:
        raise SystemExit(code)


if __name__ == "__main__":
    main()
