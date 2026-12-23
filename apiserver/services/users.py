from copy import deepcopy
from typing import Tuple

import dpath
from boltons.iterutils import remap
from mongoengine import Q

from apiserver.apierrors import errors
from apiserver.apimodels.base import UpdateResponse
from apiserver.apimodels.users import (
    CreateRequest,
    SetPreferencesRequest,
    UserRequest,
)
from apiserver.bll.project import ProjectBLL
from apiserver.bll.user import UserBLL
from apiserver.config_repo import config
from apiserver.database.errors import translate_errors_context
from apiserver.database.model.auth import Role, User as AuthUser
from apiserver.database.model.company import Company
from apiserver.database.model.user import User
from apiserver.database.utils import parse_from_call
from apiserver.service_repo import APICall, endpoint
from apiserver.utilities.json import loads, dumps

log = config.logger(__file__)
project_bll = ProjectBLL()


def get_user(call, company_id, user_id, only=None):
    """
    Get user object by the user's ID
    :param call: API call
    :param user_id: user ID
    :param only: fields to include in projection, by default all
    :return: User object
    """
    if call.identity.role in (Role.system,):
        # allow system users to get info for all users
        query = dict(id=user_id)
    else:
        query = dict(id=user_id, company=company_id)

    with translate_errors_context("retrieving user"):
        user = User.objects(**query)
        if only:
            user = user.only(*only)
        res = user.first()
        if not res:
            raise errors.bad_request.InvalidUserId(**query)

        return res.to_proper_dict()


def _without_hidden_user_fields(data: dict) -> dict:
    """
    The request with the users' hidden fields (exclude_by_default, e.g.
    preferences) dropped wherever a field is named, so that they are neither
    returned for other users nor matched or sorted on
    """
    hidden = tuple(User.get_exclude_fields())

    def is_hidden(name) -> bool:
        if not isinstance(name, str):
            return False
        name = name.lstrip("+-").replace("__", ".")
        return any(name == f or name.startswith(f"{f}.") for f in hidden)

    def names(value) -> list:
        # the field names in a projection / ordering / multi-field value: a
        # name, a list of names, or a dict, which the query builder reads by its
        # keys; anything else names none
        if isinstance(value, str):
            return [value]
        if isinstance(value, dict):
            value = list(value)
        if isinstance(value, list):
            return [v for v in value if isinstance(v, str)]
        return []

    visible_fields = [f for f in User.get_fields() if not is_hidden(f)]

    def without_hidden(field_names: list) -> list:
        # "*" stands for every field: every visible one
        result = []
        for name in field_names:
            if name == "*":
                result.extend(visible_fields)
            elif not is_hidden(name):
                result.append(name)
        return result

    data = {k: v for k, v in (data or {}).items() if not is_hidden(k)}
    # "projection" is read in place of only_fields
    for key in ("only_fields", "projection", "order_by"):
        if key in data:
            requested = names(data[key])
            data[key] = without_hidden(requested)
            # a projection of hidden fields only stays a narrow one
            if key != "order_by" and requested and not data[key]:
                data[key] = ["id"]
    for key in ("_any_", "_or_", "_all_", "_and_"):
        value = data.get(key)
        if isinstance(value, dict) and "fields" in value:
            fields = [f for f in names(value["fields"]) if not is_hidden(f)]
            data[key] = {**value, "fields": fields}
    filters = data.get("filters")
    if isinstance(filters, dict):
        data["filters"] = {k: v for k, v in filters.items() if not is_hidden(k)}
    return data


@endpoint("users.get_by_id")
def get_by_id(call: APICall, company_id, request: UserRequest):
    user_id = request.user
    user = get_user(call, company_id, user_id)
    if user_id != call.identity.user:
        # another user's hidden fields (preferences) are not returned
        for field in User.get_exclude_fields():
            user.pop(field, None)
    call.result.data = {"user": user}


@endpoint("users.get_all_ex")
def get_all_ex(call: APICall, company_id, _):
    with translate_errors_context("retrieving users"):
        res = User.get_many_with_join(
            company=company_id, query_dict=_without_hidden_user_fields(call.data)
        )

        call.result.data = {"users": res}


@endpoint("users.get_all_ex", min_version="2.8")
def get_all_ex2_8(call: APICall, company_id, _):
    with translate_errors_context("retrieving users"):
        data = _without_hidden_user_fields(call.data)
        active_in_projects = call.data.get("active_in_projects", None)
        if active_in_projects is not None:
            active_users = project_bll.get_active_users(
                company_id, active_in_projects, call.data.get("id")
            )
            active_users.discard(None)
            if not active_users:
                call.result.data = {"users": []}
                return
            data = data.copy()
            data["id"] = list(active_users)

        res = User.get_many_with_join(company=company_id, query_dict=data)

        call.result.data = {"users": res}


@endpoint("users.get_all")
def get_all(call: APICall, company_id, _):
    with translate_errors_context("retrieving users"):
        data = _without_hidden_user_fields(call.data)
        res = User.get_many(company=company_id, parameters=data, query_dict=data)

        call.result.data = {"users": res}


@endpoint("users.get_current_user")
def get_current_user(call: APICall, company_id, _):
    user_id = call.identity.user

    projection = (
        {"company.name"}.union(User.get_fields()).difference(User.get_exclude_fields())
    )
    res = User.get_many_with_join(
        query=Q(id=user_id),
        company=company_id,
        override_projection=projection,
    )

    if not res:
        raise errors.bad_request.InvalidUser("failed loading user")

    user = res[0]
    user["role"] = call.identity.role

    resp = dict(
        user=user, getting_started=config.get("apiserver.getting_started_info", None)
    )
    resp["settings"] = {
        "max_download_items": int(
            config.get("services.organization.download.max_download_items", 1000)
        )
    }
    call.result.data = resp


create_fields = {
    "name": None,
    "family_name": None,
    "given_name": None,
    "avatar": None,
    "company": Company,
    "preferences": dict,
}


@endpoint("users.create", request_data_model=CreateRequest)
def create(call: APICall):
    UserBLL.create(call.data_model)


@endpoint("users.delete")
def delete(_: APICall, __, request: UserRequest):
    UserBLL.delete(request.user)


def update_user(user_id, company_id, data: dict) -> Tuple[int, dict]:
    """
    Update user.
    :param user_id: user ID to update
    :param company_id: ID of company user belongs to
    :param data: mapping to update user by
    :return: (updated fields count, updated fields) pair
    """
    update_fields = {
        k: v for k, v in create_fields.items() if k in User.user_set_allowed()
    }
    auth_user_update_fields = ("name",)
    partial_update_dict = parse_from_call(data, update_fields, User.get_fields())
    with translate_errors_context("updating user"):
        ret = User.safe_update(company_id, user_id, partial_update_dict)
        auth_update = {
            k: v for k, v in partial_update_dict.items() if k in auth_user_update_fields
        }
        if auth_update:
            AuthUser.objects(id=user_id, company=company_id).update(**auth_update)

    return ret


@endpoint("users.update", response_data_model=UpdateResponse)
def update(call, company_id, request: UserRequest):
    user_id = request.user
    update_count, updated_fields = update_user(user_id, company_id, call.data)
    call.result.data_model = UpdateResponse(updated=update_count, fields=updated_fields)


def get_user_preferences(call: APICall, company_id):
    user_id = call.identity.user
    preferences = get_user(call, company_id, user_id, only=["preferences"]).get(
        "preferences"
    )
    if preferences and isinstance(preferences, str):
        preferences = loads(preferences)
    return preferences or {}


@endpoint("users.get_preferences")
def get_preferences(call: APICall, company_id, _):
    return {"preferences": get_user_preferences(call, company_id)}


@endpoint("users.set_preferences", request_data_model=SetPreferencesRequest)
def set_preferences(call: APICall, company_id, request: SetPreferencesRequest):
    changes = request.preferences

    def invalid_key(path, key, __):
        """
        key cannot start with "$"
        only top level keys may contain "."
        """
        if not isinstance(key, str):
            return True
        elif key.startswith("$") or (path and "." in key):
            raise errors.bad_request.FieldsValueError(
                f"Key {key} is invalid. Keys cannot start with '$' or contain '.'."
            )
        return True

    remap(changes, visit=invalid_key)

    base_preferences = get_user_preferences(call, company_id)
    new_preferences = deepcopy(base_preferences)
    for key, value in changes.items():
        try:
            dpath.new(new_preferences, key, value, separator=".")
        except Exception:
            log.exception(
                'invalid preferences update for user "{}": key=`%s`, value=`%s`',
                key,
                value,
            )
            raise errors.bad_request.InvalidPreferencesUpdate(key=key, value=value)

    if new_preferences == base_preferences:
        updated, fields = 0, {}
    else:
        with translate_errors_context("updating user preferences"):
            updated = User.objects(id=call.identity.user, company=company_id).update(
                upsert=False, preferences=dumps(new_preferences)
            )

    fields = {}
    if updated and request.return_updated:
        fields["preferences"] = new_preferences

    return {
        "updated": updated,
        "fields": fields,
    }
