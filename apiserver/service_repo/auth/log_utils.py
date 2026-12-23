import hashlib
import json
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

import jwt

from apiserver.config_repo import config

log = config.logger(__file__)

log_token_info_on_error = config.get("apiserver.auth.log_token_info_on_error", False)


_quote_chars = ('"', ",", "=", " ")
_max_value_len = 200


def quote_value(value, force_quote=False) -> str:
    """
    Render a (possibly client-controlled) value for a k=v log field so that it
    cannot forge or split a log line: capped, json-escaped if not printable,
    else quoted if forced or if it holds the field separator, a quote or an
    equals sign. Plain values are left bare so existing log greps keep matching
    """
    value = str(value)
    if len(value) > _max_value_len:
        value = value[:_max_value_len] + "..."
    if not value.isprintable():
        return json.dumps(value)
    if force_quote or any(c in value for c in _quote_chars):
        return '"{}"'.format(value.replace("\\", "\\\\").replace('"', '\\"'))
    return value


def format_call_info(info: dict) -> str:
    return ", ".join(f"{k}={quote_value(v)}" for k, v in info.items())


def _address_info(call) -> dict:
    # ip is taken from the forwarding headers when present, a client can spoof it.
    # remote_addr (the direct peer) is always logged, even when it repeats ip
    ip = call.real_ip
    info = {"ip": ip} if ip != "untrackable" else {}
    info["remote_addr"] = call.remote_addr or "-"
    return info


def get_call_context_info(call) -> dict:
    """
    Where the request came from, logged for every 401 (including failures that
    never reach authorize_token, such as basic auth)
    """
    info = _address_info(call)
    for key, value in (
        ("worker", call.get_worker()),
        ("client", call.client),
        ("user_agent", call.get_header("User-Agent")),
        ("referer", _strip_query(call.get_header("Referer"))),
        ("origin", call.get_header("Origin")),
        ("x_request_id", call.get_header("X-Request-Id")),
        ("host", call.host),
    ):
        if value:
            info[key] = value
    return info


def _strip_query(url):
    """The userinfo, query and fragment of a referer may carry secrets"""
    if not url:
        return url
    try:
        parts = urlsplit(url)
        netloc = parts.netloc.rpartition("@")[2]
        return urlunsplit(parts._replace(netloc=netloc, query="", fragment=""))
    except Exception:
        return url.split("?", 1)[0].split("#", 1)[0].rpartition("@")[2]


def get_token_context_info(call, service, action, jwt_token) -> dict:
    """
    Endpoint, addresses and token source of a token check failure. The rest of
    the request origin is logged on the 401 line; endpoint and addresses
    correlate the two lines
    """
    info = {"endpoint": f"{service}.{action}", **_address_info(call)}
    if jwt_token:
        info["token_source"] = (
            "cookie" if call.auth_cookie and jwt_token == call.auth_cookie else "header"
        )
    return info


def _format_timestamp(value):
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
    except Exception:
        return value


def get_unverified_token_info(jwt_token) -> dict:
    """
    Unverified claims and a sha256 fingerprint of a token that failed
    validation, for debugging only. Empty unless
    apiserver.auth.log_token_info_on_error is set
    """
    if not log_token_info_on_error:
        return {}

    try:
        token_bytes = jwt_token.encode() if isinstance(jwt_token, str) else jwt_token
        token_fp = hashlib.sha256(token_bytes).hexdigest()[:16]
    except Exception as ex:
        log.warning(f"Could not fingerprint token for logging: {str(ex)}")
        return {}
    info = {"token_sha256": token_fp}

    try:
        claims = jwt.decode(jwt_token, options={"verify_signature": False})
    except Exception:
        return info

    identity = claims.get("identity") or {}
    for key, value in (
        ("token_user", identity.get("user")),
        ("token_user_name", identity.get("user_name")),
        ("token_company", identity.get("company")),
        ("token_env", claims.get("env")),
        ("token_iat", _format_timestamp(claims.get("iat"))),
        ("token_exp", _format_timestamp(claims.get("exp"))),
    ):
        if value is not None:
            info[key] = value

    return info
