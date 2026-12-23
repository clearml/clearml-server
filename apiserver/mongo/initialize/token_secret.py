"""
The key that signs the tokens. A new installation generates its own key and stores it
in the settings, so that it does not run with the key published in the default
configuration (clearml/clearml-server#321). An existing installation keeps the key it
was configured with, until a key is set explicitly or generate_token_secret is enabled
"""
import secrets
from hashlib import sha256
from typing import Callable, Optional, Sequence, Tuple

from apiserver.config_repo import config
from apiserver.database.model.settings import Settings, SettingKeys
from apiserver.service_repo.auth.payload.token import set_token_secret
from .migration import check_mongo_empty

log = config.logger(__file__)

# the default token secrets published so far: the default secure.conf (current and
# older) and the public helm chart. Such a value is not a key of this installation,
# and is used only by an existing one that has no other key
PUBLISHED_TOKEN_SECRETS = (
    "Rq8FW84sSqVgq7WvBB_4EzNl9y8z8IGiDXX3C345_a5AZfcwZcwCIA",
    "7E1ua3xP9GT2(cIQOfhjp+gwN6spBeCAmN-XuugYle00I=Wc+u",
    "ymLh1ok5k5xNUQfS944Xdx9xjf0wueokqKM2dMZfHuH9ayItG2",
)
DEFAULT_TOKEN_SECRET = PUBLISHED_TOKEN_SECRETS[0]
MIN_TOKEN_SECRET_BYTES = 32


class SecretSource:
    configured = "configured"
    stored = "stored"
    generated = "generated"
    fallback = "fallback"
    not_ready = "not ready"


class TokenSecretNotReady(Exception):
    """A generated key is due and the apiserver has not stored it yet"""


def choose_secret(
    configured: Optional[str],
    stored: Optional[str],
    published_values: Sequence[str],
    generate: bool,
    may_create: bool,
) -> Tuple[str, bool]:
    """
    Return the source of the secret to use and whether a new secret is to be generated
    and stored. A configured value that is published counts as not configured. A secret
    is stored when generate is requested and none is, even if the configured one is used,
    so that removing it from the configuration later does not bring back a published one
    """
    create = stored is None and generate and may_create
    if configured and configured not in published_values:
        return SecretSource.configured, create
    if stored is not None:
        return SecretSource.stored, False
    if generate:
        if may_create:
            return SecretSource.generated, True
        return SecretSource.not_ready, False
    return SecretSource.fallback, False


def get_or_create_secret(
    key: str,
    configured: Optional[str],
    published_values: Sequence[str],
    generate: bool,
    may_create: bool,
) -> Tuple[Optional[str], str]:
    """
    Return the secret and its source, see choose_secret. The fallback returns the
    configured value (possibly None) and not_ready returns None. A secret is only
    inserted, and always read back, so that the processes that start together on
    a new installation end up with the one that was stored first
    """
    stored = Settings.get_by_key(key)
    source, create = choose_secret(
        configured, stored, published_values, generate=generate, may_create=may_create
    )
    if create:
        value = secrets.token_urlsafe(48)
        created = Settings.add_value(key, value)
        stored = Settings.get_by_key(key)
        if source == SecretSource.generated and not (created and stored == value):
            source = SecretSource.stored

    if source == SecretSource.configured:
        return configured, source
    if source in (SecretSource.stored, SecretSource.generated):
        if not (isinstance(stored, str) and stored):
            raise ValueError(f"Invalid value stored in the settings for {key}")
        return stored, source
    if source == SecretSource.fallback:
        return configured, source
    return None, source


def _get_configured_token_secret() -> Optional[str]:
    value = config.get("secure.auth.token_secret", None)
    if value is None or value == "":
        return None

    value = str(value).strip()
    if not value:
        raise ValueError("secure.auth.token_secret is blank, set a key or remove it")
    return value


# a process that resolves the key on every use logs it once
_logged = set()


def _log_once(log_func: Callable[[str], None], msg: str):
    if msg not in _logged:
        _logged.add(msg)
        log_func(msg)


def _get_token_secret(empty_db: bool, may_create: bool) -> Tuple[Optional[str], str]:
    configured = _get_configured_token_secret()
    generate = empty_db or config.get("secure.auth.generate_token_secret", False)
    secret, source = get_or_create_secret(
        SettingKeys.secure__auth__token_secret,
        configured=configured,
        published_values=PUBLISHED_TOKEN_SECRETS,
        generate=generate,
        may_create=may_create,
    )
    if source == SecretSource.not_ready:
        return secret, source

    if source == SecretSource.fallback:
        secret = secret or DEFAULT_TOKEN_SECRET

    fingerprint = sha256(secret.encode()).hexdigest()[:8]
    _log_once(log.info, f"Token signing key: {source} (fingerprint {fingerprint})")
    if secret in PUBLISHED_TOKEN_SECRETS:
        _log_once(
            log.warning,
            "The token signing key in use is a published default one, it is recommended "
            "to replace it. Set secure.auth.generate_token_secret=true "
            "or an explicit secure.auth.token_secret (e.g. openssl rand -hex 32), restart "
            "the apiserver and async_delete services, and log in again",
        )
    elif source == SecretSource.configured:
        if len(secret.encode()) < MIN_TOKEN_SECRET_BYTES:
            _log_once(
                log.warning,
                f"secure.auth.token_secret is shorter than {MIN_TOKEN_SECRET_BYTES} bytes",
            )
    elif configured in PUBLISHED_TOKEN_SECRETS:
        _log_once(
            log.info,
            "secure.auth.token_secret is a published value, the stored key is used instead",
        )

    return secret, source


def init_token_secret(empty_db: bool):
    """
    Set the token signing key of the server. Called on startup under the database
    initialization lock, before the database is initialized
    """
    secret, _ = _get_token_secret(empty_db, may_create=True)
    set_token_secret(secret)


def resolve_token_secret() -> Tuple[str, bool]:
    """
    The token signing key for a process that does not initialize the database. Return the
    key and whether it may be cached: the fallback may still be replaced by a stored key
    """
    secret, source = _get_token_secret(check_mongo_empty(), may_create=False)
    if source == SecretSource.not_ready:
        raise TokenSecretNotReady(
            "The token signing key is not stored yet, waiting for the apiserver to start"
        )
    return secret, source != SecretSource.fallback
