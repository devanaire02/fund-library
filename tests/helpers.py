import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load(name):
    return json.loads((ROOT / "tests" / "fixtures" / name).read_text(encoding="utf-8"))


def load_data(name):
    return json.loads((ROOT / "data" / name).read_text(encoding="utf-8"))
