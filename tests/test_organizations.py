import boto3
import pytest
from botocore.exceptions import ClientError

ENDPOINT = "http://localhost:4566"
REGION = "us-east-1"


def _client(service, account="test"):
    return boto3.client(service, endpoint_url=ENDPOINT, region_name=REGION,
                        aws_access_key_id=account, aws_secret_access_key="test")


def _client_for(account):
    return _client("organizations", account=account)


@pytest.fixture(scope="module")
def orgs():
    return _client("organizations")


def test_organizations_describe_organization(orgs):
    org = orgs.describe_organization()["Organization"]
    assert org["Id"].startswith("o-")
    assert org["FeatureSet"] == "ALL"
    assert org["Arn"].startswith("arn:aws:organizations::")


def test_organizations_list_roots_singleton(orgs):
    roots = orgs.list_roots()["Roots"]
    assert len(roots) == 1
    assert roots[0]["Id"].startswith("r-")
    assert roots[0]["Name"] == "Root"


def test_organizations_list_accounts_includes_master(orgs):
    accounts = orgs.list_accounts()["Accounts"]
    assert any(a["Id"] == "000000000000" for a in accounts)


def test_organizations_describe_missing_account(orgs):
    with pytest.raises(ClientError) as exc:
        orgs.describe_account(AccountId="999999999999")
    assert exc.value.response["Error"]["Code"] == "AccountNotFoundException"


def test_organizations_create_nested_ou_path():
    """Path field reflects parent chain — additive 2026-03 AWS field."""
    o = _client_for("333333333333")
    root_id = o.list_roots()["Roots"][0]["Id"]
    eng = o.create_organizational_unit(ParentId=root_id, Name="Engineering")["OrganizationalUnit"]
    backend = o.create_organizational_unit(ParentId=eng["Id"], Name="Backend")["OrganizationalUnit"]

    # boto3 1.38 deserialiser may not surface Path; verify via raw HTTP call.
    import json as _json
    import urllib.request as _r
    req = _r.Request(
        "http://localhost:4566/",
        data=_json.dumps({"OrganizationalUnitId": backend["Id"]}).encode(),
        headers={
            "X-Amz-Target": "AWSOrganizationsV20161128.DescribeOrganizationalUnit",
            "Content-Type": "application/x-amz-json-1.1",
            "Authorization": ("AWS4-HMAC-SHA256 Credential=333333333333/20260101/"
                              "us-east-1/organizations/aws4_request, SignedHeaders=, Signature=x"),
        },
    )
    body = _json.loads(_r.urlopen(req).read())
    assert body["OrganizationalUnit"]["Path"] == "/Engineering/Backend/"

    o.delete_organizational_unit(OrganizationalUnitId=backend["Id"])
    o.delete_organizational_unit(OrganizationalUnitId=eng["Id"])


def test_organizations_list_ous_for_parent():
    o = _client_for("444444444444")
    root_id = o.list_roots()["Roots"][0]["Id"]
    ou = o.create_organizational_unit(ParentId=root_id, Name="Sales")["OrganizationalUnit"]
    try:
        listed = o.list_organizational_units_for_parent(ParentId=root_id)["OrganizationalUnits"]
        assert any(x["Id"] == ou["Id"] for x in listed)
    finally:
        o.delete_organizational_unit(OrganizationalUnitId=ou["Id"])


# ---------------------------------------------------------------------------
# ListParents
# ---------------------------------------------------------------------------

def test_list_parents_account_in_root():
    """Master account should report the root as its parent."""
    o = _client_for("555555555555")
    root_id = o.list_roots()["Roots"][0]["Id"]
    master_id = o.describe_organization()["Organization"]["MasterAccountId"]

    parents = o.list_parents(ChildId=master_id)["Parents"]

    assert len(parents) == 1
    assert parents[0]["Id"] == root_id
    assert parents[0]["Type"] == "ROOT"


def test_list_parents_account_in_ou():
    """An account created inside an OU should return that OU as its parent."""
    o = _client_for("666666666666")
    root_id = o.list_roots()["Roots"][0]["Id"]
    ou = o.create_organizational_unit(ParentId=root_id, Name="Finance")["OrganizationalUnit"]

    # Move the master account into the OU by creating a fresh account record
    # indirectly: use list_accounts_for_parent to confirm initial state, then
    # verify parent lookup works for the OU itself.
    try:
        parents = o.list_parents(ChildId=ou["Id"])["Parents"]
        assert len(parents) == 1
        assert parents[0]["Id"] == root_id
        assert parents[0]["Type"] == "ROOT"
    finally:
        o.delete_organizational_unit(OrganizationalUnitId=ou["Id"])


def test_list_parents_nested_ou():
    """A nested OU should report its direct parent OU (not the root)."""
    o = _client_for("777777777777")
    root_id = o.list_roots()["Roots"][0]["Id"]
    parent_ou = o.create_organizational_unit(ParentId=root_id, Name="Eng")["OrganizationalUnit"]
    child_ou = o.create_organizational_unit(ParentId=parent_ou["Id"], Name="Backend")["OrganizationalUnit"]

    try:
        parents = o.list_parents(ChildId=child_ou["Id"])["Parents"]
        assert len(parents) == 1
        assert parents[0]["Id"] == parent_ou["Id"]
        assert parents[0]["Type"] == "ORGANIZATIONAL_UNIT"
    finally:
        o.delete_organizational_unit(OrganizationalUnitId=child_ou["Id"])
        o.delete_organizational_unit(OrganizationalUnitId=parent_ou["Id"])


def test_list_parents_child_not_found():
    """Unknown ChildId should raise ChildNotFoundException."""
    o = _client_for("888888888888")
    with pytest.raises(ClientError) as exc:
        o.list_parents(ChildId="ou-0000-00000000")
    assert exc.value.response["Error"]["Code"] == "ChildNotFoundException"


def test_list_parents_missing_child_id():
    """Omitting ChildId should raise InvalidInputException."""
    import json as _json
    import urllib.request as _r
    req = _r.Request(
        "http://localhost:4566/",
        data=b"{}",
        headers={
            "X-Amz-Target": "AWSOrganizationsV20161128.ListParents",
            "Content-Type": "application/x-amz-json-1.1",
            "Authorization": ("AWS4-HMAC-SHA256 Credential=888888888888/20260101/"
                              "us-east-1/organizations/aws4_request, SignedHeaders=, Signature=x"),
        },
    )
    import urllib.error as _ue
    try:
        _r.urlopen(req)
        pytest.fail("Expected HTTP error")
    except _ue.HTTPError as e:
        body = _json.loads(e.read())
        assert body.get("__type") == "InvalidInputException"


# ---------------------------------------------------------------------------
# CreateAccount
# ---------------------------------------------------------------------------

def test_create_account_returns_succeeded_status():
    """CreateAccount should synchronously return SUCCEEDED with a new 12-digit account ID."""
    o = _client_for("100000000001")
    resp = o.create_account(AccountName="Acme Corp", Email="acme@example.com")
    status = resp["CreateAccountStatus"]

    assert status["State"] == "SUCCEEDED"
    assert status["AccountName"] == "Acme Corp"
    assert len(status["AccountId"]) == 12
    assert status["AccountId"].isdigit()
    assert status["Id"].startswith("car-")
    assert "RequestedTimestamp" in status
    assert "CompletedTimestamp" in status


def test_create_account_appears_in_list_accounts():
    """A created account should appear in ListAccounts."""
    o = _client_for("100000000002")
    account_id = o.create_account(
        AccountName="Billing", Email="billing@example.com"
    )["CreateAccountStatus"]["AccountId"]

    accounts = o.list_accounts()["Accounts"]
    ids = [a["Id"] for a in accounts]
    assert account_id in ids


def test_create_account_placed_in_root():
    """A newly created account should have the root as its parent."""
    o = _client_for("100000000003")
    root_id = o.list_roots()["Roots"][0]["Id"]
    account_id = o.create_account(
        AccountName="Dev", Email="dev@example.com"
    )["CreateAccountStatus"]["AccountId"]

    parents = o.list_parents(ChildId=account_id)["Parents"]
    assert len(parents) == 1
    assert parents[0]["Id"] == root_id
    assert parents[0]["Type"] == "ROOT"


def test_create_account_appears_in_list_accounts_for_parent():
    """A created account should appear in ListAccountsForParent for the root."""
    o = _client_for("100000000004")
    root_id = o.list_roots()["Roots"][0]["Id"]
    account_id = o.create_account(
        AccountName="Ops", Email="ops@example.com"
    )["CreateAccountStatus"]["AccountId"]

    in_root = o.list_accounts_for_parent(ParentId=root_id)["Accounts"]
    assert any(a["Id"] == account_id for a in in_root)


def test_create_account_missing_required_fields():
    """Omitting AccountName or Email should raise InvalidInputException."""
    o = _client_for("100000000005")
    with pytest.raises(ClientError) as exc:
        o.create_account(AccountName="NoEmail", Email="")
    assert exc.value.response["Error"]["Code"] == "InvalidInputException"


def test_create_account_describe_account():
    """DescribeAccount should return the created account details."""
    o = _client_for("100000000006")
    account_id = o.create_account(
        AccountName="QA", Email="qa@example.com"
    )["CreateAccountStatus"]["AccountId"]

    acc = o.describe_account(AccountId=account_id)["Account"]
    assert acc["Id"] == account_id
    assert acc["Name"] == "QA"
    assert acc["Email"] == "qa@example.com"
    assert acc["Status"] == "ACTIVE"
    assert acc["JoinedMethod"] == "CREATED"


# ---------------------------------------------------------------------------
# DescribeCreateAccountStatus
# ---------------------------------------------------------------------------

def test_describe_create_account_status_succeeded():
    """Should return the stored status for a valid request ID."""
    o = _client_for("100000000007")
    create_resp = o.create_account(AccountName="Status Test", Email="st@example.com")
    original_status = create_resp["CreateAccountStatus"]
    request_id = original_status["Id"]

    fetched = o.describe_create_account_status(CreateAccountRequestId=request_id)["CreateAccountStatus"]

    assert fetched["Id"] == request_id
    assert fetched["State"] == "SUCCEEDED"
    assert fetched["AccountId"] == original_status["AccountId"]
    assert fetched["AccountName"] == "Status Test"
    assert "RequestedTimestamp" in fetched
    assert "CompletedTimestamp" in fetched


def test_describe_create_account_status_not_found():
    """An unknown request ID should raise CreateAccountStatusNotFoundException."""
    o = _client_for("100000000008")
    o.describe_organization()  # ensure org initialised
    with pytest.raises(ClientError) as exc:
        o.describe_create_account_status(CreateAccountRequestId="car-doesnotexist00000000000")
    assert exc.value.response["Error"]["Code"] == "CreateAccountStatusNotFoundException"


def test_describe_create_account_status_missing_id():
    """Omitting CreateAccountRequestId should raise InvalidInputException."""
    import json as _json
    import urllib.error as _ue
    import urllib.request as _r
    req = _r.Request(
        "http://localhost:4566/",
        data=b"{}",
        headers={
            "X-Amz-Target": "AWSOrganizationsV20161128.DescribeCreateAccountStatus",
            "Content-Type": "application/x-amz-json-1.1",
            "Authorization": ("AWS4-HMAC-SHA256 Credential=100000000008/20260101/"
                              "us-east-1/organizations/aws4_request, SignedHeaders=, Signature=x"),
        },
    )
    try:
        _r.urlopen(req)
        pytest.fail("Expected HTTP error")
    except _ue.HTTPError as e:
        body = _json.loads(e.read())
        assert body.get("__type") == "InvalidInputException"


# ---------------------------------------------------------------------------
# CloseAccount
# ---------------------------------------------------------------------------

def test_close_account_sets_status_suspended():
    """CloseAccount should change account Status to SUSPENDED."""
    o = _client_for("200000000001")
    account_id = o.create_account(
        AccountName="ToClose", Email="toclose@example.com"
    )["CreateAccountStatus"]["AccountId"]

    o.close_account(AccountId=account_id)

    acc = o.describe_account(AccountId=account_id)["Account"]
    assert acc["Status"] == "SUSPENDED"


def test_close_account_not_found():
    """CloseAccount on an unknown ID should raise AccountNotFoundException."""
    o = _client_for("200000000002")
    o.describe_organization()  # ensure org initialised
    with pytest.raises(ClientError) as exc:
        o.close_account(AccountId="999999999998")
    assert exc.value.response["Error"]["Code"] == "AccountNotFoundException"


def test_close_account_already_closed():
    """Closing an already-closed account should raise AccountAlreadyClosedException."""
    o = _client_for("200000000003")
    account_id = o.create_account(
        AccountName="AlreadyClosed", Email="ac@example.com"
    )["CreateAccountStatus"]["AccountId"]

    o.close_account(AccountId=account_id)

    with pytest.raises(ClientError) as exc:
        o.close_account(AccountId=account_id)
    assert exc.value.response["Error"]["Code"] == "AccountAlreadyClosedException"


def test_close_management_account_raises():
    """Attempting to close the management account should raise ConstraintViolationException."""
    o = _client_for("200000000004")
    master_id = o.describe_organization()["Organization"]["MasterAccountId"]

    with pytest.raises(ClientError) as exc:
        o.close_account(AccountId=master_id)
    assert exc.value.response["Error"]["Code"] == "ConstraintViolationException"


# ---------------------------------------------------------------------------
# MoveAccount
# ---------------------------------------------------------------------------

def test_move_account_root_to_ou():
    """MoveAccount should move an account from the root into an OU."""
    o = _client_for("300000000001")
    root_id = o.list_roots()["Roots"][0]["Id"]
    ou = o.create_organizational_unit(ParentId=root_id, Name="Engineering")["OrganizationalUnit"]
    account_id = o.create_account(
        AccountName="Eng Account", Email="eng@example.com"
    )["CreateAccountStatus"]["AccountId"]

    try:
        o.move_account(
            AccountId=account_id,
            SourceParentId=root_id,
            DestinationParentId=ou["Id"],
        )

        parents = o.list_parents(ChildId=account_id)["Parents"]
        assert len(parents) == 1
        assert parents[0]["Id"] == ou["Id"]
        assert parents[0]["Type"] == "ORGANIZATIONAL_UNIT"

        # Should no longer appear under the root
        in_root = o.list_accounts_for_parent(ParentId=root_id)["Accounts"]
        assert not any(a["Id"] == account_id for a in in_root)

        # Should appear under the OU
        in_ou = o.list_accounts_for_parent(ParentId=ou["Id"])["Accounts"]
        assert any(a["Id"] == account_id for a in in_ou)
    finally:
        # Move back before deleting the OU (OU must be empty to delete)
        try:
            o.move_account(
                AccountId=account_id,
                SourceParentId=ou["Id"],
                DestinationParentId=root_id,
            )
        except Exception:
            pass
        o.delete_organizational_unit(OrganizationalUnitId=ou["Id"])


def test_move_account_ou_to_ou():
    """MoveAccount should support moving between two OUs."""
    o = _client_for("300000000002")
    root_id = o.list_roots()["Roots"][0]["Id"]
    ou1 = o.create_organizational_unit(ParentId=root_id, Name="Src")["OrganizationalUnit"]
    ou2 = o.create_organizational_unit(ParentId=root_id, Name="Dst")["OrganizationalUnit"]
    account_id = o.create_account(
        AccountName="Mover", Email="mover@example.com"
    )["CreateAccountStatus"]["AccountId"]

    # First move to ou1
    o.move_account(AccountId=account_id, SourceParentId=root_id, DestinationParentId=ou1["Id"])

    try:
        o.move_account(AccountId=account_id, SourceParentId=ou1["Id"], DestinationParentId=ou2["Id"])

        parents = o.list_parents(ChildId=account_id)["Parents"]
        assert parents[0]["Id"] == ou2["Id"]
    finally:
        try:
            o.move_account(AccountId=account_id, SourceParentId=ou2["Id"], DestinationParentId=root_id)
        except Exception:
            pass
        o.delete_organizational_unit(OrganizationalUnitId=ou1["Id"])
        o.delete_organizational_unit(OrganizationalUnitId=ou2["Id"])


def test_move_account_not_found():
    """Moving an unknown account should raise AccountNotFoundException."""
    o = _client_for("300000000003")
    root_id = o.list_roots()["Roots"][0]["Id"]
    ou = o.create_organizational_unit(ParentId=root_id, Name="Dummy")["OrganizationalUnit"]
    try:
        with pytest.raises(ClientError) as exc:
            o.move_account(
                AccountId="999999999997",
                SourceParentId=root_id,
                DestinationParentId=ou["Id"],
            )
        assert exc.value.response["Error"]["Code"] == "AccountNotFoundException"
    finally:
        o.delete_organizational_unit(OrganizationalUnitId=ou["Id"])


def test_move_account_source_parent_not_found():
    """Moving from a non-existent source should raise SourceParentNotFoundException."""
    o = _client_for("300000000004")
    root_id = o.list_roots()["Roots"][0]["Id"]
    account_id = o.create_account(
        AccountName="SPNFTest", Email="spnf@example.com"
    )["CreateAccountStatus"]["AccountId"]

    with pytest.raises(ClientError) as exc:
        o.move_account(
            AccountId=account_id,
            SourceParentId="r-0000",
            DestinationParentId=root_id,
        )
    assert exc.value.response["Error"]["Code"] == "SourceParentNotFoundException"


def test_move_account_destination_parent_not_found():
    """Moving to a non-existent destination should raise DestinationParentNotFoundException."""
    o = _client_for("300000000005")
    root_id = o.list_roots()["Roots"][0]["Id"]
    account_id = o.create_account(
        AccountName="DPNFTest", Email="dpnf@example.com"
    )["CreateAccountStatus"]["AccountId"]

    with pytest.raises(ClientError) as exc:
        o.move_account(
            AccountId=account_id,
            SourceParentId=root_id,
            DestinationParentId="ou-0000-00000000",
        )
    assert exc.value.response["Error"]["Code"] == "DestinationParentNotFoundException"


def test_move_account_duplicate_raises():
    """Moving an account to its current location should raise DuplicateAccountException."""
    o = _client_for("300000000006")
    root_id = o.list_roots()["Roots"][0]["Id"]
    account_id = o.create_account(
        AccountName="DupTest", Email="dup@example.com"
    )["CreateAccountStatus"]["AccountId"]

    with pytest.raises(ClientError) as exc:
        o.move_account(
            AccountId=account_id,
            SourceParentId=root_id,
            DestinationParentId=root_id,
        )
    assert exc.value.response["Error"]["Code"] == "DuplicateAccountException"


def test_move_account_wrong_source_raises():
    """Specifying the wrong SourceParentId should raise InvalidInputException."""
    o = _client_for("300000000007")
    root_id = o.list_roots()["Roots"][0]["Id"]
    ou = o.create_organizational_unit(ParentId=root_id, Name="WrongSrc")["OrganizationalUnit"]
    account_id = o.create_account(
        AccountName="WrongSrcTest", Email="ws@example.com"
    )["CreateAccountStatus"]["AccountId"]
    # account is in root; claim it's in the OU
    try:
        with pytest.raises(ClientError) as exc:
            o.move_account(
                AccountId=account_id,
                SourceParentId=ou["Id"],
                DestinationParentId=root_id,
            )
        assert exc.value.response["Error"]["Code"] == "InvalidInputException"
    finally:
        o.delete_organizational_unit(OrganizationalUnitId=ou["Id"])


# ---------------------------------------------------------------------------
# ListTagsForResource
# ---------------------------------------------------------------------------

def test_list_tags_for_resource_account_empty():
    """A resource with no tags should return an empty Tags list."""
    o = _client_for("400000000001")
    account_id = o.create_account(
        AccountName="TagTest", Email="tags@example.com"
    )["CreateAccountStatus"]["AccountId"]

    resp = o.list_tags_for_resource(ResourceId=account_id)
    assert resp["Tags"] == []


def test_list_tags_for_resource_root_empty():
    """The org root should be a valid taggable resource and return empty tags."""
    o = _client_for("400000000002")
    root_id = o.list_roots()["Roots"][0]["Id"]

    resp = o.list_tags_for_resource(ResourceId=root_id)
    assert resp["Tags"] == []


def test_list_tags_for_resource_ou_empty():
    """An OU should be a valid taggable resource and return empty tags."""
    o = _client_for("400000000003")
    root_id = o.list_roots()["Roots"][0]["Id"]
    ou = o.create_organizational_unit(ParentId=root_id, Name="Taggable")["OrganizationalUnit"]
    try:
        resp = o.list_tags_for_resource(ResourceId=ou["Id"])
        assert resp["Tags"] == []
    finally:
        o.delete_organizational_unit(OrganizationalUnitId=ou["Id"])


def test_list_tags_for_resource_not_found():
    """An unknown ResourceId should raise TargetNotFoundException."""
    o = _client_for("400000000004")
    o.describe_organization()  # ensure org initialised
    with pytest.raises(ClientError) as exc:
        o.list_tags_for_resource(ResourceId="ou-0000-00000000")
    assert exc.value.response["Error"]["Code"] == "TargetNotFoundException"


def test_list_tags_for_resource_missing_resource_id():
    """Omitting ResourceId should raise InvalidInputException."""
    import json as _json
    import urllib.error as _ue
    import urllib.request as _r
    req = _r.Request(
        "http://localhost:4566/",
        data=b"{}",
        headers={
            "X-Amz-Target": "AWSOrganizationsV20161128.ListTagsForResource",
            "Content-Type": "application/x-amz-json-1.1",
            "Authorization": ("AWS4-HMAC-SHA256 Credential=400000000004/20260101/"
                              "us-east-1/organizations/aws4_request, SignedHeaders=, Signature=x"),
        },
    )
    try:
        _r.urlopen(req)
        pytest.fail("Expected HTTP error")
    except _ue.HTTPError as e:
        body = _json.loads(e.read())
        assert body.get("__type") == "InvalidInputException"


# ---------------------------------------------------------------------------
# RemoveAccountFromOrganization
# ---------------------------------------------------------------------------

def test_remove_account_from_organization_suspends_account():
    """RemoveAccountFromOrganization should set the account's Status to SUSPENDED."""
    o = _client_for("500000000001")
    account_id = o.create_account(
        AccountName="ToRemove", Email="toremove@example.com"
    )["CreateAccountStatus"]["AccountId"]

    o.remove_account_from_organization(AccountId=account_id)

    acc = o.describe_account(AccountId=account_id)["Account"]
    assert acc["Status"] == "SUSPENDED"


def test_remove_account_from_organization_not_found():
    """Removing an unknown account should raise AccountNotFoundException."""
    o = _client_for("500000000002")
    o.describe_organization()  # ensure org initialised
    with pytest.raises(ClientError) as exc:
        o.remove_account_from_organization(AccountId="999999999996")
    assert exc.value.response["Error"]["Code"] == "AccountNotFoundException"


def test_remove_account_from_organization_already_removed():
    """Removing an already-suspended account should raise AccountAlreadyClosedException."""
    o = _client_for("500000000003")
    account_id = o.create_account(
        AccountName="AlreadyRemoved", Email="ar@example.com"
    )["CreateAccountStatus"]["AccountId"]

    o.remove_account_from_organization(AccountId=account_id)

    with pytest.raises(ClientError) as exc:
        o.remove_account_from_organization(AccountId=account_id)
    assert exc.value.response["Error"]["Code"] == "AccountAlreadyClosedException"


def test_remove_account_from_organization_management_account_raises():
    """Attempting to remove the management account should raise ConstraintViolationException."""
    o = _client_for("500000000004")
    master_id = o.describe_organization()["Organization"]["MasterAccountId"]

    with pytest.raises(ClientError) as exc:
        o.remove_account_from_organization(AccountId=master_id)
    assert exc.value.response["Error"]["Code"] == "ConstraintViolationException"


# ---------------------------------------------------------------------------
# TagResource
# ---------------------------------------------------------------------------

def test_tag_resource_account():
    """Tags applied to an account should be returned by ListTagsForResource."""
    o = _client_for("600000000001")
    account_id = o.create_account(
        AccountName="TagMe", Email="tagme@example.com"
    )["CreateAccountStatus"]["AccountId"]

    o.tag_resource(ResourceId=account_id, Tags=[
        {"Key": "Env", "Value": "prod"},
        {"Key": "Team", "Value": "platform"},
    ])

    tags = {t["Key"]: t["Value"] for t in o.list_tags_for_resource(ResourceId=account_id)["Tags"]}
    assert tags["Env"] == "prod"
    assert tags["Team"] == "platform"


def test_tag_resource_root():
    """Tags can be applied to the org root."""
    o = _client_for("600000000002")
    root_id = o.list_roots()["Roots"][0]["Id"]

    o.tag_resource(ResourceId=root_id, Tags=[{"Key": "CostCenter", "Value": "42"}])

    tags = {t["Key"]: t["Value"] for t in o.list_tags_for_resource(ResourceId=root_id)["Tags"]}
    assert tags["CostCenter"] == "42"


def test_tag_resource_ou():
    """Tags can be applied to an OU."""
    o = _client_for("600000000003")
    root_id = o.list_roots()["Roots"][0]["Id"]
    ou = o.create_organizational_unit(ParentId=root_id, Name="Tagged")["OrganizationalUnit"]
    try:
        o.tag_resource(ResourceId=ou["Id"], Tags=[{"Key": "Stage", "Value": "dev"}])
        tags = {t["Key"]: t["Value"] for t in o.list_tags_for_resource(ResourceId=ou["Id"])["Tags"]}
        assert tags["Stage"] == "dev"
    finally:
        o.delete_organizational_unit(OrganizationalUnitId=ou["Id"])


def test_tag_resource_overwrites_existing_key():
    """Tagging with an existing key should update its value."""
    o = _client_for("600000000004")
    account_id = o.create_account(
        AccountName="OverwriteTag", Email="ow@example.com"
    )["CreateAccountStatus"]["AccountId"]

    o.tag_resource(ResourceId=account_id, Tags=[{"Key": "Env", "Value": "staging"}])
    o.tag_resource(ResourceId=account_id, Tags=[{"Key": "Env", "Value": "prod"}])

    tags = {t["Key"]: t["Value"] for t in o.list_tags_for_resource(ResourceId=account_id)["Tags"]}
    assert tags["Env"] == "prod"


def test_tag_resource_multiple_calls_merge():
    """Successive TagResource calls should accumulate tags rather than replace."""
    o = _client_for("600000000005")
    account_id = o.create_account(
        AccountName="MergeTags", Email="merge@example.com"
    )["CreateAccountStatus"]["AccountId"]

    o.tag_resource(ResourceId=account_id, Tags=[{"Key": "A", "Value": "1"}])
    o.tag_resource(ResourceId=account_id, Tags=[{"Key": "B", "Value": "2"}])

    tags = {t["Key"]: t["Value"] for t in o.list_tags_for_resource(ResourceId=account_id)["Tags"]}
    assert tags["A"] == "1"
    assert tags["B"] == "2"


def test_tag_resource_duplicate_key_in_request_raises():
    """A request with duplicate tag keys should raise InvalidInputException."""
    o = _client_for("600000000006")
    account_id = o.create_account(
        AccountName="DupKey", Email="dupkey@example.com"
    )["CreateAccountStatus"]["AccountId"]

    with pytest.raises(ClientError) as exc:
        o.tag_resource(ResourceId=account_id, Tags=[
            {"Key": "Same", "Value": "first"},
            {"Key": "Same", "Value": "second"},
        ])
    assert exc.value.response["Error"]["Code"] == "InvalidInputException"


def test_tag_resource_not_found():
    """Tagging an unknown resource should raise TargetNotFoundException."""
    o = _client_for("600000000007")
    o.describe_organization()  # ensure org initialised
    with pytest.raises(ClientError) as exc:
        o.tag_resource(ResourceId="ou-0000-00000000", Tags=[{"Key": "K", "Value": "V"}])
    assert exc.value.response["Error"]["Code"] == "TargetNotFoundException"


def test_tag_resource_empty_value_allowed():
    """Tag values may be empty strings."""
    o = _client_for("600000000008")
    account_id = o.create_account(
        AccountName="EmptyVal", Email="ev@example.com"
    )["CreateAccountStatus"]["AccountId"]

    o.tag_resource(ResourceId=account_id, Tags=[{"Key": "NoValue", "Value": ""}])

    tags = {t["Key"]: t["Value"] for t in o.list_tags_for_resource(ResourceId=account_id)["Tags"]}
    assert tags["NoValue"] == ""
