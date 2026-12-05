"""The worker process: `uv run support-worker`.

Until Step 5.1 it only proves the point of D-015: it is a second entry point into the same
package, loading the same settings and database code as the api, without any HTTP.
"""

import asyncio
import sys

from sqlalchemy import make_url

from support_agent.config import settings
from support_agent.db.health import database_is_reachable
from support_agent.db.session import engine


async def startup_check() -> bool:
    try:
        return await database_is_reachable(engine)
    finally:
        await engine.dispose()


def main() -> None:
    url = make_url(settings.database_url)
    ok = asyncio.run(startup_check(), loop_factory=asyncio.SelectorEventLoop)
    if not ok:
        print(f"Worker: database {url.database!r} at {url.host}:{url.port} is unreachable")
        sys.exit(1)
    print(f"Worker: database {url.database!r} at {url.host}:{url.port} is reachable.")
    print("Worker: nothing to do yet; the queue consumer arrives in Step 5.1.")


if __name__ == "__main__":
    main()
