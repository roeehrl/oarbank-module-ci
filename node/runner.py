"""oarbank-ci, node side (runner protocol 1). The logic lives in oarbank_ci/runner.py."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from oarbank_ci.runner import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
