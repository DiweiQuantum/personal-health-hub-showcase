import os
from pathlib import Path
import subprocess

import pytest


@pytest.mark.skipif(not os.environ.get('PHH_P4_PLAYWRIGHT'), reason='requires pinned Playwright npm module')
@pytest.mark.parametrize('engine', ['chromium', 'webkit'])
def test_installed_shell_upgrade_failure_and_rollback(engine):
    harness = Path(__file__).with_name('shell_cache_browser.cjs')
    subprocess.run(['node', str(harness), engine], cwd=harness.parent.parent, check=True, timeout=90)
