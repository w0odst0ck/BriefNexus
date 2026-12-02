"""intel 包入口 — 使 `python -m briefnexus <子命令>` 可用"""
import sys

from briefnexus.cli import main

if __name__ == "__main__":
    sys.exit(main())
