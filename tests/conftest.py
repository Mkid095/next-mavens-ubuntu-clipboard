"""Shared test setup.

- import the package straight from src/
- when XAUTHORITY is not exported (e.g. a test run from a non-login
  shell), find the Mutter Xwayland cookie so the live tests can reach
  the session display; otherwise they simply skip.
"""
import glob
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if os.environ.get("DISPLAY") and not os.environ.get("XAUTHORITY"):
    cookies = glob.glob(f"/run/user/{os.getuid()}/.mutter-Xwaylandauth.*")
    if cookies:
        os.environ["XAUTHORITY"] = max(cookies, key=os.path.getmtime)
