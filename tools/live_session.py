"""Entry point of the live session runner; the launcher starts it as ``python -I tools/live_session.py``."""

import sys
from pathlib import Path

# ``python -I`` leaves the repo root off sys.path, so add it before importing the package.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from live_runner.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
