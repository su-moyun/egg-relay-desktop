"""PyInstaller entry script for Egg Relay desktop.

PyInstaller executes entry scripts as top-level modules, which breaks
relative imports (``from .worker_entry import ...``). Importing the package
through its absolute name from this launcher avoids that problem while
keeping ``worker_entry.py`` unchanged for ``python -m`` usage.
"""

import multiprocessing

from egg_relay_desktop.worker_entry import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
