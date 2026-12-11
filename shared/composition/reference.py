"""Fixture loader for running the gateway composition engine from the source tree."""
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "api"))
from app.composition import Run, check


def load(name):
    return json.loads((HERE / name).read_text())
