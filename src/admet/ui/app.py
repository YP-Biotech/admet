"""The Qt control window: on a kernel's service (admet serve --gui control), or standalone on a home."""

import argparse
from pathlib import Path


def desktop_lock(directory):
    from PySide6.QtCore import QLockFile

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(directory / "desktop-owner.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        raise RuntimeError("Another ADMET Qt desktop owns this session; close it first")
    return lock


def run_desktop(service=None, *, home=None, simulated=False):
    """The control window on SERVICE, else on a service of HOME, until it closes; one desktop a session."""
    from PySide6.QtCore import QStandardPaths
    from admet.ui.backend import DesktopBackend
    from admet.ui.control import run_control_app

    directory = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericDataLocation)) / "admet"
    lock = desktop_lock(directory)
    try:
        return run_control_app(DesktopBackend(simulated=simulated, service=service, home=home))
    finally:
        lock.unlock()


def main(argv=None):
    parser = argparse.ArgumentParser(description="ADMET Qt desktop")
    parser.add_argument("--home", help="the admet home to use instead of ADMET_HOME or ~/.admet")
    args = parser.parse_args(argv)
    try:
        return run_desktop(home=args.home)
    except RuntimeError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
