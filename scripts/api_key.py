"""Make a new API key for the service (S4-05, decision 38); free, writes nothing.

Usage: uv run python scripts/api_key.py --name demo
Prints a `name:secret` entry for API_KEYS in .env. The name must have an [api.keys.<name>]
table in config.toml (its access groups and limits). Paste the entry into .env yourself
(API_KEYS=demo:...,ehs-demo:...); this script never writes .env, so a key never lands in a file
you did not choose.
"""

import argparse
import secrets

from factory_docs.config import load_config
from factory_docs.service.auth import ENV_NAME

SECRET_BYTES = 32  # 43 URL-safe characters: no ":" or ",", which separate the entries


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--name", required=True, help="a key name from [api.keys] in config.toml")
    args = parser.parse_args()
    keys = load_config().api.keys
    if args.name not in keys:
        parser.error(f"--name: no [api.keys.{args.name}] table; known: {', '.join(sorted(keys))}")
    groups = ", ".join(keys[args.name].groups)
    print(f"# Key {args.name!r} (groups: {groups}). Add this entry to {ENV_NAME} in .env:")
    print(f"{args.name}:{secrets.token_urlsafe(SECRET_BYTES)}")


if __name__ == "__main__":
    main()
