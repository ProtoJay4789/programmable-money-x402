"""Tests run with simulation ON. Production defaults it OFF (see ALLOW_SIMULATION in gateway.py)."""
import os

os.environ.setdefault("ALLOW_SIMULATION", "1")
