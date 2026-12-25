"""
Haydar — Fast, local semantic file search for Windows.

Find files by what they contain, not what they're named.
"""

import os

# Set before importing Chroma or the Hub, including in spawned workers.
os.environ["ANONYMIZED_TELEMETRY"] = "False"
os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"

__version__ = "0.8.0"
__app_name__ = "haydar"
