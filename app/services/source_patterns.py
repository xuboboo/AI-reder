"""Shared source identifier validation without loading collector implementations."""
import re

APPID_RE = re.compile(r"(?:[0-9a-f]{32}|\d+)")
