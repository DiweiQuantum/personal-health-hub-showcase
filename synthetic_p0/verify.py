"""Run the complete candidate pytest suite with no Python IP sockets or real settings.

From the PHH project directory, using a Python with the project's dev extras:
    python -B -m synthetic_p0.verify
"""
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory


def no_ip_sockets(event, args):
    if event in {'socket.bind', 'socket.connect'} and args[0].family in {socket.AF_INET, socket.AF_INET6}:
        raise RuntimeError(f'IP sockets are forbidden in synthetic regression: {event}')


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    if Path.cwd() != root:
        raise SystemExit('run from the PHH project directory')
    sys.addaudithook(no_ip_sockets)
    with TemporaryDirectory(prefix='phh-p0-regression-') as work:
        os.environ.clear()
        os.environ.update(HOME=work, TMPDIR=work, PATH='/usr/bin:/bin',
                          PERSONAL_HEALTH_HUB_DB=str(Path(work) / 'import.sqlite3'),
                          PERSONAL_HEALTH_HUB_ENABLE_RAW='0', PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
        import pytest

        return pytest.main(['-o', 'addopts=', '-q', '-p', 'no:cacheprovider',
                            f'--basetemp={work}/pytest', 'tests'])


if __name__ == '__main__':
    raise SystemExit(main())
