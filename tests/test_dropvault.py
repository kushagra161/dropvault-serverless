"""Full user journey on mocked AWS: upload via presigned URL → S3 trigger → share link → limited downloads."""
import json
import os
import sys
from pathlib import Path

import boto3
import pytest
import requests
from moto import mock_aws

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
R = "ap-south-1"


@pytest.fixture
def env():
    os.environ.update(AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test", AWS_DEFAULT_REGION=R,
                      AWS_REGION=R, USER_QUOTA_MB="1")
    with mock_aws():
        boto3.client("s3", region_name=R).create_bucket(
            Bucket="dropvault-files", CreateBucketConfiguration={"LocationConstraint": R})
        ddb = boto3.client("dynamodb", region_name=R)
        ddb.create_table(TableName="dropvault-files", BillingMode="PAY_PER_REQUEST",
                         KeySchema=[{"AttributeName": "owner", "KeyType": "HASH"},
                                    {"AttributeName": "file_id", "KeyType": "RANGE"}],
                         AttributeDefinitions=[{"AttributeName": "owner", "AttributeType": "S"},
                                               {"AttributeName": "file_id", "AttributeType": "S"}])
        ddb.create_table(TableName="dropvault-shares", BillingMode="PAY_PER_REQUEST",
                         KeySchema=[{"AttributeName": "token", "KeyType": "HASH"}],
                         AttributeDefinitions=[{"AttributeName": "token", "AttributeType": "S"}])
        import importlib

        import app
        import on_upload
        importlib.reload(app)
        yield app, on_upload


def call(app, route, uid="user-1", body=None, **params):
    ev = {"routeKey": route, "pathParameters": params, "body": json.dumps(body or {})}
    if uid:
        ev["requestContext"] = {"authorizer": {"jwt": {"claims": {"sub": uid}}}}
    r = app.handler(ev)
    return r["statusCode"], (json.loads(r["body"]) if r["body"] else None), r["headers"]


def upload(app, on_upload, data=b"hello dropvault", ctype="text/plain", uid="user-1"):
    code, body, _ = call(app, "POST /files", uid, {"name": "notes.txt", "content_type": ctype, "size": len(data)})
    assert code == 201
    put = requests.put(body["upload_url"], data=data, headers=body["required_headers"], timeout=10)
    assert put.status_code == 200
    key = f"users/{uid}/{body['file_id']}/notes.txt"
    on_upload.handler({"Records": [{"s3": {"bucket": {"name": "dropvault-files"}, "object": {"key": key}}}]})
    return body["file_id"]


def test_upload_share_and_download_limit(env):
    app, on_upload = env
    fid = upload(app, on_upload)
    code, files, _ = call(app, "GET /files")
    assert files[0]["status"] == "ready"

    code, share, _ = call(app, "POST /files/{id}/share", body={"max_downloads": 2}, id=fid)
    token = share["share_path"].split("/")[-1]
    for _ in range(2):
        code, _, headers = call(app, "GET /s/{token}", uid=None, token=token)
        assert code == 302 and requests.get(headers["Location"], timeout=10).content == b"hello dropvault"
    assert call(app, "GET /s/{token}", uid=None, token=token)[0] == 410  # limit reached
    assert call(app, "GET /s/{token}", uid=None, token="guess")[0] == 410


def test_isolation_validation_and_quota(env):
    app, on_upload = env
    fid = upload(app, on_upload)
    assert call(app, "GET /files/{id}", uid="attacker", id=fid)[0] == 404
    assert call(app, "DELETE /files/{id}", uid="attacker", id=fid)[0] == 404
    assert call(app, "GET /files", uid=None)[0] == 401
    assert call(app, "POST /files", body={"name": "x.exe", "content_type": "application/x-msdownload",
                                          "size": 10})[0] == 400
    code, _body, _ = call(app, "POST /files", body={"name": "big.zip", "content_type": "application/zip",
                                                   "size": 2 * 1024 * 1024})
    assert code == 413  # 1 MB quota in tests
    assert call(app, "DELETE /files/{id}", id=fid)[0] == 204


def test_upload_that_lies_about_type_is_rejected(env):
    app, on_upload = env
    _code, body, _ = call(app, "POST /files", body={"name": "a.txt", "content_type": "text/plain", "size": 5})
    key = f"users/user-1/{body['file_id']}/a.txt"
    boto3.client("s3", region_name=R).put_object(Bucket="dropvault-files", Key=key, Body=b"12345",
                                                 ContentType="application/x-sh")
    out = on_upload.handler({"Records": [{"s3": {"bucket": {"name": "dropvault-files"}, "object": {"key": key}}}]})
    assert out["results"] == [(body["file_id"], "rejected")]
