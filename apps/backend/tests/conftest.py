import sys
from pathlib import Path

# Add apps/backend to sys.path so app and tests modules are discoverable by pytest
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import cleanup_isolated_test_env, setup_isolated_test_env

# Isolate database, ChromaDB, and upload paths before any test imports `app.*`
setup_isolated_test_env()


def pytest_unconfigure(config):
    """Dispose engines, remove temporary test data, and restore os.environ."""
    cleanup_isolated_test_env()
