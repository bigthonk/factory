"""Read one JSON task on stdin. Print one JSON preflight result on stdout."""
import argparse
import json
import os
import sys
from pathlib import Path

from integrations.exograph.preflight import Claim
from providers.contract import strict_json
from providers.memory.launch import TOKEN_VARIABLE
from providers.memory.settings import MemoryConfig, Secret, load_config

from . import preflight


def _broker(reference):
    if reference != os.environ.get("FACTORY_MEMORY_REF"):
        return None
    return Secret(os.environ[TOKEN_VARIABLE], int(os.environ["FACTORY_MEMORY_EXPIRES"]))


def _catalog(path):
    data = strict_json(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise ValueError
    return {key: Claim(**value) for key, value in data.items()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", help="trusted provider memory settings")
    parser.add_argument("--catalog", help="trusted public claim vocabulary")
    parser.add_argument("--disabled", action="store_true", help="ignore all memory settings")
    options = parser.parse_args(argv)
    try:
        task = strict_json(sys.stdin.buffer.read().decode("utf-8"))
        config = MemoryConfig() if options.disabled or not options.config else load_config(options.config)
        catalog = None if config.mode == "disabled" else _catalog(options.catalog)
        result = preflight(task, config, catalog=catalog, broker=_broker)
    except (TypeError, ValueError, OSError):
        parser.error("invalid task, read settings or catalog")
    print(json.dumps(result.to_dict()))


if __name__ == "__main__":
    main()
