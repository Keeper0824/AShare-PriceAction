from __future__ import annotations

import os
from pathlib import Path

from pa_rule_engine.cli import main


if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parent)
    raise SystemExit(main())

