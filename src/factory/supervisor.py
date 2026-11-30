"""Supervisor de invocações aprovadas, com retomada pelo SQLite."""

import argparse
import asyncio
import json
import logging
import sys
from contextlib import redirect_stdout
from pathlib import Path

from .db import get_pending_task_runs, initialize_db
from .runner import RUN_ERRORS, run_task
from .telemetry import configure_phoenix

logger = logging.getLogger(__name__)


async def recover_pending(db_path: Path) -> dict[str, int]:
    recovered = 0
    failed = 0
    for pending in await get_pending_task_runs(db_path):
        try:
            completed = await run_task(
                db_path, pending.user_id, pending.session_id, "recover",
            )
        except RUN_ERRORS as error:
            logger.warning(
                "Retomada da invocação %s falhou (%s).",
                pending.invocation_id,
                type(error).__name__,
            )
            failed += 1
        else:
            if completed is not None:
                recovered += 1
    return {"recovered": recovered, "failed": failed}


async def _supervise(db_path: Path, interval: float, once: bool) -> dict[str, int]:
    await initialize_db(db_path)
    while True:
        summary = await recover_pending(db_path)
        if once:
            return summary
        if any(summary.values()):
            logger.info("Rodada de recuperação %s", summary)
        await asyncio.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="Recupera invocações aprovadas da fábrica.")
    parser.add_argument("--db", type=Path, required=True, help="Arquivo SQLite.")
    parser.add_argument("--workers", type=int, choices=[1], default=1)
    parser.add_argument("--interval", type=float, default=15, help="Intervalo em segundos.")
    parser.add_argument("--once", action="store_true", help="Executa uma rodada e termina.")
    args = parser.parse_args()
    if not 0 < args.interval < float("inf"):
        parser.error("--interval precisa ser um número positivo de segundos.")

    logging.basicConfig(level=logging.WARNING)
    logger.setLevel(logging.INFO)
    try:
        # O ADK pode encaminhar logs do LiteLLM para stdout durante a execução.
        with redirect_stdout(sys.stderr):
            configure_phoenix()
            summary = asyncio.run(_supervise(args.db.resolve(), args.interval, args.once))
    except RUN_ERRORS as error:
        parser.exit(1, f"{error}\n")
    except KeyboardInterrupt:
        return

    print(json.dumps(summary))
    raise SystemExit(int(summary["failed"] > 0))


if __name__ == "__main__":
    main()
