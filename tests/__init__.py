"""The test suite for Night Watch."""

from __future__ import annotations

import unittest


def load_tests(loader, tests, pattern):  # noqa: ARG001 - unittest hook
    """Discover every test module in this package."""
    return loader.discover(start_dir=__path__[0], pattern="test_*.py", top_level_dir=None)


if __name__ == "__main__":
    unittest.main()
