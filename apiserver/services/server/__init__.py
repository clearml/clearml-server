import re
from datetime import datetime

from pyhocon.config_tree import ConfigTree, NoneValue

from apiserver.apierrors import errors
from apiserver.apimodels.server import (
    ReportStatsOptionRequest,
    ReportStatsOptionResponse,
    GetConfigRequest,
)
from apiserver.bll.statistics.stats_reporter import StatisticsReporter
from apiserver.config_repo import config
from apiserver.config.info import get_version, get_build_number, get_commit_number
from apiserver.database.errors import translate_errors_context
from apiserver.database.model import Company
from apiserver.database.model.company import ReportStatsOption
from apiserver.database.model.settings import Settings, SettingKeys
from apiserver.service_repo import ServiceRepo, APICall, endpoint


@endpoint("server.get_stats")
def get_stats(call: APICall):
    call.result.data = StatisticsReporter.get_statistics(
        company_id=call.identity.company
    )


# Besides the secure section, which is never returned, server.config redacts on a
# best effort basis by name: the values of settings and of url query / fragment
# parameters named like a secret, and the user info of urls
_REDACTED = "<redacted>"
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
# not crossing the path, the query or the fragment, so "?email=a@b.com" keeps the
# host, up to the last "@" before them, so an "@" inside the password is covered
_url_user_info_pattern = re.compile(r"(://)[^/?#\s]*@")
# also at the start of the value, as in "AccountKey=...;AccountName=..." strings
_url_param_pattern = re.compile(r"(^|[?&;#])([^=?&;#\s]+)=([^&;#\s]+)")


def _is_secret_name(name: str) -> bool:
    words = _word_pattern.findall(name)
    if words and words[-1].lower() in _secret_last_words:
        return True
    joined = re.sub(r"[^a-z0-9]", "", name.lower())
    return any(part in joined for part in _secret_parts)


def _redact_url_param(match: re.Match) -> str:
    sep, name, value = match.groups()
    return f"{sep}{name}={_REDACTED if _is_secret_name(name) else value}"


def _redact(value, key: str = ""):
    if isinstance(value, dict):
        return {k: _redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        # list items are judged by the name of the list
        return [_redact(v, key) for v in value]
    if value is None or isinstance(value, bool) or value == "":
        return value
    if _is_secret_name(key):
        return _REDACTED
    if isinstance(value, str):
        value = _url_user_info_pattern.sub(rf"\1{_REDACTED}@", value)
        return _url_param_pattern.sub(_redact_url_param, value)
    return value


def _remove_none_value(x):
    """
    Pyhocon bug in Python 3: leaves dummy "NoneValue"s in tree,
    see: https://github.com/chimpler/pyhocon/issues/111
    """
    if isinstance(x, dict):
        return {key: _remove_none_value(value) for key, value in x.items()}
    if isinstance(x, list):
        return list(map(_remove_none_value, x))
    if isinstance(x, NoneValue):
        return None
    return x


@endpoint("server.config")
def get_config(call: APICall, _, request: GetConfigRequest):
    path = request.path
    if not path:
        c = config.to_dict()
        c.pop("secure", None)
        call.result.data = _redact(_remove_none_value(c))
        return

    # the secure section holds the server secrets: never returned, also not
    # when asked for by its path. The path is parsed as config.get parses it
    keys = ConfigTree.parse_key(path)
    if keys and keys[0] == "secure":
        raise errors.bad_request.ValidationError(
            "the secure configuration is not returned", path=path
        )
    try:
        value = config.get(path)
    except (KeyError, IndexError):
        # IndexError: pyhocon on a path made of separators only, e.g. "."
        raise errors.bad_request.ValidationError("unknown config path", path=path)
    value = _remove_none_value(dict(value) if isinstance(value, dict) else value)
    # a path to a single value (not a section) is answered as {"value": ...},
    # judged as a secret by the last key of the path
    call.result.data = (
        _redact(value)
        if isinstance(value, dict)
        else {"value": _redact(value, keys[-1])}
    )


@endpoint("server.endpoints")
def get_endpoints(call: APICall):
    call.result.data = ServiceRepo.endpoints_summary()


@endpoint("server.info")
def info(call: APICall):
    call.result.data = {
        "version": get_version(),
        "build": get_build_number(),
        "commit": get_commit_number(),
    }


@endpoint("server.info", min_version="2.8")
def info_2_8(call: APICall):
    info(call)
    call.result.data["uid"] = Settings.get_by_key(SettingKeys.server__uuid)


@endpoint("server.info", min_version="2.12")
def info_2_12(call: APICall):
    info(call)
    call.result.data["api_version"] = str(ServiceRepo.max_endpoint_version())


@endpoint(
    "server.report_stats_option",
    request_data_model=ReportStatsOptionRequest,
    response_data_model=ReportStatsOptionResponse,
)
def report_stats(call: APICall, company: str, request: ReportStatsOptionRequest):
    if not StatisticsReporter.supported:
        result = ReportStatsOptionResponse(supported=False)
    else:
        enabled = request.enabled
        with translate_errors_context():
            query = Company.objects(id=company)
            if enabled is None:
                stats_option = query.first().defaults.stats_option
            else:
                stats_option = ReportStatsOption(
                    enabled=enabled,
                    enabled_time=datetime.utcnow(),
                    enabled_version=get_version(),
                    enabled_user=call.identity.user,
                )
                updated = query.update(defaults__stats_option=stats_option)
                if not updated:
                    raise errors.server_error.InternalError(
                        f"Failed setting report_stats to {enabled}"
                    )
        data = stats_option.to_mongo()
        data["current_version"] = get_version()
        result = ReportStatsOptionResponse(**data)

    call.result.data_model = result
