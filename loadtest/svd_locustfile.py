"""Entry point for Secure Vibe Delivery's performance check.

SVD starts Locust in its own process, which doesn't see the shell's
LOADTEST_PASSWORD. This reads it from the project's .env when it isn't set,
then loads the normal locustfile, so its loadtest-* guard and its
no-Claude-calls defaults still apply.
"""

import os
from pathlib import Path

if not os.environ.get("LOADTEST_PASSWORD"):
    env = Path(__file__).resolve().parent.parent / ".env"
    for line in env.read_text().splitlines():
        line = line.strip().removeprefix("export ").strip()
        if line.startswith("LOADTEST_PASSWORD="):
            os.environ["LOADTEST_PASSWORD"] = line.split("=", 1)[1].strip().strip("'\"")
            break

from locustfile import *  # noqa: E402,F401,F403
