"""Shared dotenv location for all settings classes.

Order of precedence (later wins for the same key):
1. BOOKING_ENV_FILE=<path>: use only that file (for example .env.production on the server).
2. Otherwise .env, then .env.local. .env.local exists only on developer machines and keeps
   local runs safe (payments disabled, no live calls) even when .env holds production values.
Real process environment variables always win over any file.
"""

import os

# The test package sets BOOKING_IGNORE_ENV_FILE=1 so local live credentials never reach test runs.
if os.getenv("BOOKING_IGNORE_ENV_FILE") == "1":
    ENV_FILE = None
elif os.getenv("BOOKING_ENV_FILE"):
    ENV_FILE = os.getenv("BOOKING_ENV_FILE")
else:
    ENV_FILE = (".env", ".env.local")
