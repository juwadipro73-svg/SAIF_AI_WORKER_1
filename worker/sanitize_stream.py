"""Sanitize piped tool output while preserving its normal workflow display."""
import sys

from error_utils import sanitize

for line in sys.stdin:
    print(sanitize(line), end="", flush=True)
