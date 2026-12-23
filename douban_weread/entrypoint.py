from __future__ import annotations

import sys


def main() -> None:
    if sys.argv[1:3] == ["weread", "batch"]:
        from douban_weread.doubao_batch import main as batch

        raise SystemExit(batch(["--weread-only", *sys.argv[3:]]))

    if len(sys.argv) > 2 and sys.argv[1:3] == ["weread", "capabilities"]:
        from douban_weread.weread_capabilities_cli import run as run_weread_capabilities

        raise SystemExit(run_weread_capabilities(sys.argv[3:]))

    if len(sys.argv) > 2 and sys.argv[1:3] == ["weread", "diagnose"]:
        from douban_weread.weread_diagnose_cli import run as run_weread_diagnose

        raise SystemExit(run_weread_diagnose(sys.argv[3:]))

    if len(sys.argv) > 2 and sys.argv[1:3] == ["weread", "watch"]:
        from douban_weread.weread_watch_cli import run as run_weread_watch

        raise SystemExit(run_weread_watch(sys.argv[3:]))

    if len(sys.argv) > 2 and sys.argv[1:3] == ["weread", "shelf"]:
        from douban_weread.weread_shelf_router_cli import run as run_weread_shelf

        raise SystemExit(run_weread_shelf(sys.argv[3:]))

    if len(sys.argv) > 1 and sys.argv[1] == "weread":
        from douban_weread.weread_cli import run as run_weread

        raise SystemExit(run_weread(sys.argv[2:]))

    from douban_weread.cli import main as run_douban

    run_douban()
