from pathlib import Path
from typing import Union

SYNTHETIC_CONFIG_PATH = "/srv/example-data/private-tree"
SCHEMA_INVALID_CONFIG = '{"exclude_dirs": "%s"}' % SYNTHETIC_CONFIG_PATH
INVALID_ENCODING_CONFIG = b"\xff\xfe{"


def write_repository_config(repo_path: Path, text: Union[str, bytes] = "{}") -> Path:
    config_file = Path(repo_path) / ".code-indexer" / "config.json"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        config_file.write_bytes(text)
    else:
        config_file.write_text(text)
    return config_file
