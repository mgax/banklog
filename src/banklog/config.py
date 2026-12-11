import os
import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Config:
    secrets: dict
    data_dir: Path

    @property
    def ledger_dir(self) -> Path:
        return self.data_dir / "ledger"

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def state_path(self) -> Path:
        # In the ledger repo, so it is versioned and backed up along with the transactions.
        return self.ledger_dir / "state.json"


def load_config() -> Config:
    secrets_path = Path(os.environ.get("BANKLOG_SECRETS", "secrets.toml"))
    with secrets_path.open("rb") as f:
        secrets = tomllib.load(f)
    data_dir = Path(os.environ.get("BANKLOG_DATA", "data"))
    return Config(secrets=secrets, data_dir=data_dir)
