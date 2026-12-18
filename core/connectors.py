"""User-visible Gemini connector names, independent of persisted IDs and audit channels."""

import os

LOCAL_NAME = os.environ.get("FAST_HOST_LOCAL_NAME", "win-host" if os.name == "nt" else "host")
CLOUD_NAME = os.environ.get("FAST_HOST_CLOUD_NAME", "WinOnline" if os.name == "nt" else "Online")
