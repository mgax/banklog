import json
import os
from pathlib import Path


class State:
    """Bank links (GoCardless requisitions), keyed by the name chosen at link time."""

    def __init__(self, path: Path):
        self.path = path
        self.links: dict[str, dict] = {}
        if path.exists():
            self.links = json.loads(path.read_text())["links"]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"links": self.links}, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, self.path)
