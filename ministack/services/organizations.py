"""
AWS Organizations stub.

JSON 1.1 protocol, target prefix ``AWSOrganizationsV20161128``.

Models a single-master-account organization. The master is whatever account
the request is made under (resolved via ``get_account_id``); the org returns
itself as ALL-features by default. Accounts and OUs are stored in
account-scoped state so each tenant gets its own org.

Includes the ``Path`` field on Account and OrganizationalUnit per the
2026-03-31 AWS additive change.
"""

import copy
import json
import logging
import time

from ministack.core.persistence import load_state
from ministack.core.responses import (
    AccountScopedDict,
    error_response_json,
    get_account_id,
    new_uuid,
)

logger = logging.getLogger("organizations")


# Per-master-account state. Each account that calls Organizations gets its
# own org graph; that mirrors how local-emulator multi-tenancy works.
_orgs = AccountScopedDict()              # singleton "self" -> Organization dict
_accounts = AccountScopedDict()          # account_id -> Account dict
_ous = AccountScopedDict()               # ou_id -> OU dict (with ParentId)
_roots = AccountScopedDict()             # root_id -> Root dict (single root)
_create_statuses = AccountScopedDict()   # request_id -> CreateAccountStatus dict
_tags = AccountScopedDict()              # resource_id -> {key: value} tag dict


def reset():
    _orgs.clear()
    _accounts.clear()
    _ous.clear()
    _roots.clear()
    _create_statuses.clear()
    _tags.clear()


def get_state():
    return {
        "orgs": copy.deepcopy(_orgs),
        "accounts": copy.deepcopy(_accounts),
        "ous": copy.deepcopy(_ous),
        "roots": copy.deepcopy(_roots),
        "create_statuses": copy.deepcopy(_create_statuses),
        "tags": copy.deepcopy(_tags),
    }


def restore_state(data):
    if not data:
        return
    for store, key in (
        (_orgs, "orgs"), (_accounts, "accounts"),
        (_ous, "ous"), (_roots, "roots"),
        (_create_statuses, "create_statuses"),
        (_tags, "tags"),
    ):
        store.clear()
        for k, v in (data.get(key) or {}).items():
            store[k] = v


def _json(status, body):
    return status, {"Content-Type": "application/x-amz-json-1.1"}, json.dumps(body).encode()


def _ensure_org():
    """Lazily initialise the org for the current master account."""
    if "self" in _orgs:
        return
    master = get_account_id()
    org_id = "o-" + new_uuid().replace("-", "")[:10]
    root_id = "r-" + new_uuid().replace("-", "")[:6]
    _orgs["self"] = {
        "Id": org_id,
        "Arn": f"arn:aws:organizations::{master}:organization/{org_id}",
        "FeatureSet": "ALL",
        "MasterAccountArn": f"arn:aws:organizations::{master}:account/{org_id}/{master}",
        "MasterAccountId": master,
        "MasterAccountEmail": f"master+{master}@ministack.local",
        "AvailablePolicyTypes": [
            {"Type": "SERVICE_CONTROL_POLICY", "Status": "ENABLED"},
        ],
    }
    _roots[root_id] = {
        "Id": root_id,
        "Arn": f"arn:aws:organizations::{master}:root/{org_id}/{root_id}",
        "Name": "Root",
        "PolicyTypes": [],
    }
    # Master account record
    _accounts[master] = {
        "Id": master,
        "Arn": f"arn:aws:organizations::{master}:account/{org_id}/{master}",
        "Email": f"master+{master}@ministack.local",
        "Name": "Master Account",
        "Status": "ACTIVE",
        "JoinedMethod": "INVITED",
        "JoinedTimestamp": int(time.time()),
        "Path": "/",
        "_ParentId": root_id,
    }


def _public_account(a: dict) -> dict:
    return {k: v for k, v in a.items() if not k.startswith("_")}


def _public_ou(o: dict) -> dict:
    return {k: v for k, v in o.items() if not k.startswith("_")}


def _describe_organization(_payload):
    _ensure_org()
    return _json(200, {"Organization": dict(_orgs["self"])})


def _list_roots(_payload):
    _ensure_org()
    return _json(200, {"Roots": list(_roots.values()), "NextToken": None})


def _list_accounts(_payload):
    _ensure_org()
    return _json(200, {
        "Accounts": [_public_account(a) for a in _accounts.values()],
        "NextToken": None,
    })


def _describe_account(payload):
    _ensure_org()
    aid = payload.get("AccountId")
    if not aid:
        return error_response_json("InvalidInputException", "AccountId is required", 400)
    a = _accounts.get(aid)
    if not a:
        return error_response_json("AccountNotFoundException",
                                   f"Account {aid} not found", 400)
    return _json(200, {"Account": _public_account(a)})


def _list_organizational_units_for_parent(payload):
    _ensure_org()
    parent_id = payload.get("ParentId") or ""
    out = [_public_ou(o) for o in _ous.values() if o.get("_ParentId") == parent_id]
    return _json(200, {"OrganizationalUnits": out, "NextToken": None})


def _list_accounts_for_parent(payload):
    _ensure_org()
    parent_id = payload.get("ParentId") or ""
    out = [_public_account(a) for a in _accounts.values()
           if a.get("_ParentId") == parent_id]
    return _json(200, {"Accounts": out, "NextToken": None})


def _create_organizational_unit(payload):
    _ensure_org()
    parent_id = payload.get("ParentId")
    name = payload.get("Name")
    if not parent_id or not name:
        return error_response_json("InvalidInputException",
                                   "ParentId and Name are required", 400)
    org_id = _orgs["self"]["Id"]
    master = get_account_id()
    ou_id = f"ou-{parent_id.split('-')[-1][:4]}-{new_uuid().replace('-','')[:10]}"
    parent_ou = _ous.get(parent_id)
    parent_path = (parent_ou or {}).get("Path", "/")
    rec = {
        "Id": ou_id,
        "Arn": f"arn:aws:organizations::{master}:ou/{org_id}/{ou_id}",
        "Name": name,
        "Path": (parent_path.rstrip("/") + "/" + name + "/") if parent_path != "/" else f"/{name}/",
        "_ParentId": parent_id,
    }
    _ous[ou_id] = rec
    return _json(200, {"OrganizationalUnit": _public_ou(rec)})


def _describe_organizational_unit(payload):
    _ensure_org()
    ou_id = payload.get("OrganizationalUnitId")
    o = _ous.get(ou_id) if ou_id else None
    if not o:
        return error_response_json("OrganizationalUnitNotFoundException",
                                   f"OU {ou_id} not found", 400)
    return _json(200, {"OrganizationalUnit": _public_ou(o)})


def _delete_organizational_unit(payload):
    _ensure_org()
    ou_id = payload.get("OrganizationalUnitId")
    if not ou_id or ou_id not in _ous:
        return error_response_json("OrganizationalUnitNotFoundException",
                                   f"OU {ou_id} not found", 400)
    del _ous[ou_id]
    return _json(200, {})


def _gen_account_id():
    """Return a random-looking but valid 12-digit AWS account ID."""
    raw = int(new_uuid().replace("-", ""), 16)
    return str(raw % 10 ** 12).zfill(12)


def _parent_exists(parent_id):
    """Return True when parent_id refers to an existing root or OU."""
    return parent_id in _roots or parent_id in _ous


def _create_account(payload):
    _ensure_org()
    account_name = payload.get("AccountName")
    email = payload.get("Email")
    if not account_name or not email:
        return error_response_json("InvalidInputException",
                                   "AccountName and Email are required", 400)

    org_id = _orgs["self"]["Id"]
    master = get_account_id()

    # Generate a unique 12-digit account ID.
    new_id = _gen_account_id()
    while new_id in _accounts:
        new_id = _gen_account_id()

    # New accounts land in the root by default.
    root_id = next(iter(_roots))
    now = int(time.time())

    _accounts[new_id] = {
        "Id": new_id,
        "Arn": f"arn:aws:organizations::{master}:account/{org_id}/{new_id}",
        "Email": email,
        "Name": account_name,
        "Status": "ACTIVE",
        "JoinedMethod": "CREATED",
        "JoinedTimestamp": now,
        "Path": "/",
        "_ParentId": root_id,
    }

    request_id = "car-" + new_uuid().replace("-", "")[:26]
    status = {
        "Id": request_id,
        "AccountId": new_id,
        "AccountName": account_name,
        "State": "SUCCEEDED",
        "RequestedTimestamp": now,
        "CompletedTimestamp": now,
    }
    _create_statuses[request_id] = status

    return _json(200, {"CreateAccountStatus": status})


def _close_account(payload):
    _ensure_org()
    aid = payload.get("AccountId")
    if not aid:
        return error_response_json("InvalidInputException", "AccountId is required", 400)

    master = get_account_id()
    if aid == master:
        return error_response_json(
            "ConstraintViolationException",
            "CANNOT_CLOSE_MANAGEMENT_ACCOUNT: You attempted to close the management account.",
            400,
        )

    a = _accounts.get(aid)
    if not a:
        return error_response_json("AccountNotFoundException",
                                   f"Account {aid} not found", 400)

    if a["Status"] == "SUSPENDED":
        return error_response_json("AccountAlreadyClosedException",
                                   f"Account {aid} is already closed", 400)

    a["Status"] = "SUSPENDED"
    return _json(200, {})


def _move_account(payload):
    _ensure_org()
    aid = payload.get("AccountId")
    src_id = payload.get("SourceParentId")
    dst_id = payload.get("DestinationParentId")

    if not aid or not src_id or not dst_id:
        return error_response_json(
            "InvalidInputException",
            "AccountId, SourceParentId, and DestinationParentId are required",
            400,
        )

    a = _accounts.get(aid)
    if not a:
        return error_response_json("AccountNotFoundException",
                                   f"Account {aid} not found", 400)

    if not _parent_exists(src_id):
        return error_response_json("SourceParentNotFoundException",
                                   f"Source parent {src_id} not found", 400)

    if not _parent_exists(dst_id):
        return error_response_json("DestinationParentNotFoundException",
                                   f"Destination parent {dst_id} not found", 400)

    if a.get("_ParentId") != src_id:
        return error_response_json(
            "InvalidInputException",
            f"Account {aid} is not in the specified source parent {src_id}",
            400,
        )

    if src_id == dst_id:
        return error_response_json("DuplicateAccountException",
                                   f"Account {aid} is already in the specified destination", 400)

    a["_ParentId"] = dst_id
    return _json(200, {})


def _resource_exists(resource_id):
    """Return True when resource_id refers to a taggable resource (account, root, or OU)."""
    return resource_id in _accounts or resource_id in _roots or resource_id in _ous


def _tag_resource(payload):
    _ensure_org()
    resource_id = payload.get("ResourceId")
    tags_input = payload.get("Tags")
    if not resource_id:
        return error_response_json("InvalidInputException", "ResourceId is required", 400)
    if tags_input is None:
        return error_response_json("InvalidInputException", "Tags is required", 400)
    if not _resource_exists(resource_id):
        return error_response_json(
            "TargetNotFoundException",
            f"We can't find a root, OU, account, or policy with the TargetId that you specified: {resource_id}",
            400,
        )
    # Validate: duplicate keys in this request are not allowed.
    keys_seen = set()
    for tag in tags_input:
        k = tag.get("Key")
        if not k:
            return error_response_json("InvalidInputException",
                                       "Each tag must have a non-empty Key", 400)
        if k in keys_seen:
            return error_response_json(
                "InvalidInputException",
                f"DUPLICATE_TAG_KEY: Duplicate tag key: {k}",
                400,
            )
        keys_seen.add(k)
    tag_dict = _tags.get(resource_id) or {}
    for tag in tags_input:
        tag_dict[tag["Key"]] = tag.get("Value", "")
    _tags[resource_id] = tag_dict
    return _json(200, {})


def _list_tags_for_resource(payload):
    _ensure_org()
    resource_id = payload.get("ResourceId")
    if not resource_id:
        return error_response_json("InvalidInputException", "ResourceId is required", 400)
    if not _resource_exists(resource_id):
        return error_response_json(
            "TargetNotFoundException",
            f"We can't find a root, OU, account, or policy with the TargetId that you specified: {resource_id}",
            400,
        )
    tag_dict = _tags.get(resource_id) or {}
    tags = [{"Key": k, "Value": v} for k, v in tag_dict.items()]
    return _json(200, {"Tags": tags, "NextToken": None})


def _describe_create_account_status(payload):
    _ensure_org()
    request_id = payload.get("CreateAccountRequestId")
    if not request_id:
        return error_response_json("InvalidInputException",
                                   "CreateAccountRequestId is required", 400)
    status = _create_statuses.get(request_id)
    if not status:
        return error_response_json(
            "CreateAccountStatusNotFoundException",
            f"We can't find a create account request with the CreateAccountRequestId "
            f"that you specified: {request_id}",
            400,
        )
    return _json(200, {"CreateAccountStatus": status})


def _list_parents(payload):
    _ensure_org()
    child_id = payload.get("ChildId")
    if not child_id:
        return error_response_json("InvalidInputException", "ChildId is required", 400)

    # Locate the child in accounts or OUs; roots are not valid children.
    if child_id in _accounts:
        parent_id = _accounts[child_id].get("_ParentId")
    elif child_id in _ous:
        parent_id = _ous[child_id].get("_ParentId")
    else:
        return error_response_json(
            "ChildNotFoundException",
            f"We can't find a child with the ChildId that you specified: {child_id}",
            400,
        )

    if not parent_id:
        return _json(200, {"Parents": [], "NextToken": None})

    if parent_id in _roots:
        parent_type = "ROOT"
    else:
        parent_type = "ORGANIZATIONAL_UNIT"

    return _json(200, {"Parents": [{"Id": parent_id, "Type": parent_type}], "NextToken": None})


_DISPATCH = {
    "DescribeOrganization": _describe_organization,
    "ListRoots": _list_roots,
    "ListAccounts": _list_accounts,
    "DescribeAccount": _describe_account,
    "ListAccountsForParent": _list_accounts_for_parent,
    "ListOrganizationalUnitsForParent": _list_organizational_units_for_parent,
    "CreateAccount": _create_account,
    "DescribeCreateAccountStatus": _describe_create_account_status,
    "CloseAccount": _close_account,
    "RemoveAccountFromOrganization": _close_account,
    "MoveAccount": _move_account,
    "CreateOrganizationalUnit": _create_organizational_unit,
    "DescribeOrganizationalUnit": _describe_organizational_unit,
    "DeleteOrganizationalUnit": _delete_organizational_unit,
    "ListParents": _list_parents,
    "ListTagsForResource": _list_tags_for_resource,
    "TagResource": _tag_resource,
}


async def handle_request(method, path, headers, body, query_params):
    target = headers.get("X-Amz-Target") or headers.get("x-amz-target") or ""
    op = target.split(".", 1)[1] if "." in target else target
    if not op:
        return error_response_json("InvalidAction", "missing X-Amz-Target", 400)

    body_text = body.decode("utf-8") if isinstance(body, bytes) else (body or "")
    try:
        payload = json.loads(body_text) if body_text else {}
    except json.JSONDecodeError:
        return error_response_json("SerializationException", "invalid JSON body", 400)

    fn = _DISPATCH.get(op)
    if fn is None:
        return error_response_json("InvalidAction",
                                   f"Operation '{op}' not implemented", 400)
    return fn(payload)


# Restore persisted state on module load if persistence is enabled.
_restored = load_state("organizations")
if _restored:
    restore_state(_restored)
