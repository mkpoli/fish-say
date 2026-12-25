"""Imported by every test module: keeps test runs out of the real state folder and voting settings."""

import atexit
import os
import tempfile

_folder = tempfile.TemporaryDirectory()
atexit.register(_folder.cleanup)
os.environ["FISH_SAY_STATE"] = os.path.join(_folder.name, "state")
os.environ["FISH_SAY_VOTES"] = os.path.join(_folder.name, "votes.toml")
