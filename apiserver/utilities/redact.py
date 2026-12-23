"""
Secrets in texts that are logged or answered, redacted on a best effort basis:
the user info of urls (scheme://user:password@host) and the values of url query
or fragment parameters named like a secret (...?tlsCertificateKeyFilePassword=x)
"""

import re

REDACTED = "<redacted>"

# a name is secret if its last word is one of these...
_secret_last_words = {
    "key",
    "keys",
    "token",
    "tokens",
    "secret",
    "secrets",
    "password",
    "passwords",
    "passwd",
    "pass",
    "pwd",
    "pw",
    "passphrase",
    "passphrases",
    "auth",
    "authorization",
    "credentials",
    "creds",
    "cred",
    "dsn",
    "signature",
    "sig",
    "apikey",
    "jwt",
    "bearer",
}
# ...or if it contains one of these, with the separators removed
_secret_parts = (
    "password",
    "passwd",
    "passphrase",
    "secret",
    "credential",
    "privatekey",
    "connectionstring",
    "apikey",
    "accesstoken",
    "authmechanismproperties",
)
# the words of snake_case, kebab-case and camelCase names (APIKey: API, Key)
_word_pattern = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
# not crossing the path or the query, so "?email=a@b.com" keeps the host, up to
# the last "@" before them, so an "@" inside the password is covered. A "#" is
# crossed: drivers such as pymongo take an unencoded "#" in a password
_url_user_info_pattern = re.compile(r"(://)[^/?\s]*@")
# also at the start of the value, as in "AccountKey=...;AccountName=..." strings
_url_param_pattern = re.compile(r"(^|[?&;#])([^=?&;#\s]+)=([^&;#\s]+)")


def is_secret_name(name: str) -> bool:
    words = _word_pattern.findall(name)
    if words and words[-1].lower() in _secret_last_words:
        return True
    joined = re.sub(r"[^a-z0-9]", "", name.lower())
    return any(part in joined for part in _secret_parts)


def _redact_url_param(match: re.Match) -> str:
    sep, name, value = match.groups()
    return f"{sep}{name}={REDACTED if is_secret_name(name) else value}"


def redact_url_secrets(text: str) -> str:
    """The text with the user info of every url in it, and the values of the
    parameters named like a secret, replaced by REDACTED"""
    text = _url_user_info_pattern.sub(rf"\1{REDACTED}@", text)
    return _url_param_pattern.sub(_redact_url_param, text)


def redacted_for_log(value) -> str:
    """
    A connection string, a url or a list of them, as it may be logged: its text
    with the secrets redacted (see redact_url_secrets)
    """
    return redact_url_secrets(str(value))
