"""API keys (S4-05, decision 38).

The secrets live only in .env: `API_KEYS=name:secret,name2:secret2` (`make api-key NAME=...`
makes one). Each name needs a `[api.keys.<name>]` table in config.toml with the key's access
groups (they replace `[registry] caller_groups`) and its limits (service.quota, S4-09). The service
refuses to start on a name with no table, a secret shorter than MIN_SECRET_CHARS, the
.env.example placeholder, or a name or secret given twice; the messages never show a secret.

A request presents its key in the `X-API-Key` header. It is compared with every secret in
constant time (`hmac.compare_digest`, with no early exit), so the response time does not say how
much of a key was right. A missing or wrong key is 401 `unauthorized`.
"""

import hmac
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import APIKeyHeader

from factory_docs.config import Config
from factory_docs.service.errors import ApiError

ENV_NAME = "API_KEYS"
HEADER = "X-API-Key"
MIN_SECRET_CHARS = 24
PLACEHOLDER = "replace-me-with-make-api-key"  # what .env.example holds


class ApiKeyError(ValueError):
    """API_KEYS in .env does not fit config.toml or the rules above."""


@dataclass(frozen=True)
class Caller:
    """Who sent a request: the key's name and its access groups."""

    name: str
    groups: list[str]


def parse_api_keys(text: str, config: Config) -> dict[str, str]:
    """name: secret from the API_KEYS value; raises ApiKeyError (never naming a secret)."""
    keys: dict[str, str] = {}
    for n, entry in enumerate(text.split(","), 1):
        entry = entry.strip()
        if not entry:
            continue
        name, sep, secret = entry.partition(":")
        name, secret = name.strip(), secret.strip()
        if not sep or not name or not secret:
            raise ApiKeyError(f"{ENV_NAME} entry {n} is not name:secret")
        if name not in config.api.keys:
            raise ApiKeyError(
                f"{ENV_NAME}: key {name!r} has no [api.keys.{name}] table in config.toml "
                f"(known: {', '.join(sorted(config.api.keys))})"
            )
        if name in keys:
            raise ApiKeyError(f"{ENV_NAME}: key {name!r} is given twice")
        if secret == PLACEHOLDER:
            raise ApiKeyError(
                f"{ENV_NAME}: key {name!r} still has the .env.example placeholder; "
                "run `make api-key NAME=...` and paste its line into .env"
            )
        if len(secret) < MIN_SECRET_CHARS:
            raise ApiKeyError(
                f"{ENV_NAME}: the secret of key {name!r} is shorter than {MIN_SECRET_CHARS} "
                "characters; run `make api-key NAME=...`"
            )
        if secret in keys.values():
            raise ApiKeyError(f"{ENV_NAME}: key {name!r} has the same secret as another key")
        keys[name] = secret
    if not keys:
        raise ApiKeyError(
            f"{ENV_NAME} is not set in .env: run `make api-key NAME=demo` and paste its line"
        )
    return keys


class KeyRing:
    """The configured keys; `match` names the key a presented secret belongs to."""

    def __init__(self, keys: dict[str, str]):
        self._keys = [(name, secret.encode("utf-8")) for name, secret in keys.items()]

    def match(self, presented: str | None) -> str | None:
        if not presented:
            return None
        given = presented.encode("utf-8")
        found = None
        for name, secret in self._keys:  # every key is compared: no early exit
            if hmac.compare_digest(given, secret):
                found = name
        return found


header_scheme = APIKeyHeader(name=HEADER, auto_error=False)


def require_key(
    request: Request, presented: Annotated[str | None, Depends(header_scheme)]
) -> Caller:
    """The caller of a request with a valid key; 401 otherwise."""
    services = request.app.state.services
    name = services.keys.match(presented)
    if name is None:
        message = f"Missing {HEADER} header." if not presented else f"Unknown {HEADER}."
        raise ApiError(401, "unauthorized", message)
    request.state.caller = name  # S4-17: the key name label of the request's HTTP metrics
    return Caller(name, list(services.config.api.keys[name].groups))
