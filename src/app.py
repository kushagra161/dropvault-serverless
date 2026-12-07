"""DropVault API Lambda (API Gateway HTTP API, Cognito JWT authorizer).

Routes
  POST   /files                 -> presigned S3 PUT URL (direct browser upload, Lambda never touches bytes)
  GET    /files                 -> list my files
  GET    /files/{id}            -> presigned download URL (owner only)
  DELETE /files/{id}            -> delete object + metadata
  POST   /files/{id}/share      -> create expiring, download-limited share link
  GET    /s/{token}             -> public: redirect to file if link still valid (no auth)
"""
import json
import os
import re
import secrets
import time
import uuid

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

BUCKET = os.getenv("BUCKET", "dropvault-files")
FILES_TABLE = os.getenv("FILES_TABLE", "dropvault-files")
SHARES_TABLE = os.getenv("SHARES_TABLE", "dropvault-shares")
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "100"))
QUOTA_MB = int(os.getenv("USER_QUOTA_MB", "1024"))
ALLOWED_TYPES = set(os.getenv("ALLOWED_TYPES", "application/pdf,image/png,image/jpeg,text/plain,application/zip,"
                                                "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
                    .split(","))
SAFE_NAME = re.compile(r"[^A-Za-z0-9._ -]")


def _region():
    return os.getenv("AWS_REGION", "ap-south-1")


def s3():
    return boto3.client("s3", region_name=_region())


def table(name):
    return boto3.resource("dynamodb", region_name=_region()).Table(name)


def resp(code, body=None, headers=None):
    return {"statusCode": code, "headers": {"Content-Type": "application/json", **(headers or {})},
            "body": json.dumps(body, default=str) if body is not None else ""}


def user_id(event):
    claims = event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {})
    return claims.get("sub")


def _get_owned(uid, file_id):
    item = table(FILES_TABLE).get_item(Key={"owner": uid, "file_id": file_id}).get("Item")
    return item


def create_upload(uid, body):
    name = SAFE_NAME.sub("_", str(body.get("name", "")))[:120]
    ctype = body.get("content_type", "")
    try:
        size = int(body.get("size", 0))
    except (TypeError, ValueError):
        size = 0
    if not name or ctype not in ALLOWED_TYPES:
        return resp(400, {"error": "name and an allowed content_type are required",
                          "allowed": sorted(ALLOWED_TYPES)})
    if not 0 < size <= MAX_FILE_MB * 1024 * 1024:
        return resp(400, {"error": f"size must be between 1 byte and {MAX_FILE_MB} MB"})

    used = sum(int(i.get("size", 0)) for i in
               table(FILES_TABLE).query(KeyConditionExpression=Key("owner").eq(uid))["Items"])
    if used + size > QUOTA_MB * 1024 * 1024:
        return resp(413, {"error": "storage quota exceeded", "used_bytes": used})

    file_id = uuid.uuid4().hex
    key = f"users/{uid}/{file_id}/{name}"
    table(FILES_TABLE).put_item(Item={"owner": uid, "file_id": file_id, "name": name, "key": key,
                                      "size": size, "content_type": ctype, "status": "pending",
                                      "created_at": int(time.time())})
    url = s3().generate_presigned_url(
        "put_object", ExpiresIn=900,
        Params={"Bucket": BUCKET, "Key": key, "ContentType": ctype, "ServerSideEncryption": "AES256"})
    return resp(201, {"file_id": file_id, "upload_url": url, "expires_in": 900,
                      "required_headers": {"Content-Type": ctype, "x-amz-server-side-encryption": "AES256"}})


def list_files(uid):
    items = table(FILES_TABLE).query(KeyConditionExpression=Key("owner").eq(uid))["Items"]
    return resp(200, [{k: i[k] for k in ("file_id", "name", "size", "status", "created_at")} for i in items])


def download(uid, file_id):
    item = _get_owned(uid, file_id)
    if not item or item["status"] != "ready":
        return resp(404, {"error": "file not found"})
    url = s3().generate_presigned_url("get_object", ExpiresIn=300, Params={
        "Bucket": BUCKET, "Key": item["key"],
        "ResponseContentDisposition": f'attachment; filename="{item["name"]}"'})
    return resp(200, {"download_url": url, "expires_in": 300})


def delete(uid, file_id):
    item = _get_owned(uid, file_id)
    if not item:
        return resp(404, {"error": "file not found"})
    s3().delete_object(Bucket=BUCKET, Key=item["key"])
    table(FILES_TABLE).delete_item(Key={"owner": uid, "file_id": file_id})
    return resp(204)


def create_share(uid, file_id, body):
    item = _get_owned(uid, file_id)
    if not item or item["status"] != "ready":
        return resp(404, {"error": "file not found"})
    hours = min(max(int(body.get("expires_hours", 24)), 1), 168)
    max_dl = min(max(int(body.get("max_downloads", 5)), 1), 100)
    token = secrets.token_urlsafe(16)  # 128-bit unguessable token
    expires = int(time.time()) + hours * 3600
    table(SHARES_TABLE).put_item(Item={"token": token, "owner": uid, "file_id": file_id, "key": item["key"],
                                       "name": item["name"], "remaining": max_dl, "expires_at": expires})
    return resp(201, {"share_path": f"/s/{token}", "expires_at": expires, "max_downloads": max_dl})


def open_share(token):
    now = int(time.time())
    try:
        # Atomic decrement: concurrent clicks can never exceed the download limit
        share = table(SHARES_TABLE).update_item(
            Key={"token": token},
            UpdateExpression="SET remaining = remaining - :one",
            ConditionExpression="attribute_exists(#t) AND remaining > :zero AND expires_at > :now",
            ExpressionAttributeNames={"#t": "token"},
            ExpressionAttributeValues={":one": 1, ":zero": 0, ":now": now},
            ReturnValues="ALL_NEW")["Attributes"]
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return resp(410, {"error": "link expired, used up, or invalid"})
        raise
    url = s3().generate_presigned_url("get_object", ExpiresIn=60, Params={
        "Bucket": BUCKET, "Key": share["key"],
        "ResponseContentDisposition": f'attachment; filename="{share["name"]}"'})
    return resp(302, headers={"Location": url})


def handler(event, _context=None):
    route = event.get("routeKey", "")
    params = event.get("pathParameters") or {}
    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return resp(400, {"error": "invalid JSON"})

    if route == "GET /s/{token}":
        return open_share(params.get("token", ""))

    uid = user_id(event)
    if not uid:
        return resp(401, {"error": "unauthorized"})
    routes = {
        "POST /files": lambda: create_upload(uid, body),
        "GET /files": lambda: list_files(uid),
        "GET /files/{id}": lambda: download(uid, params["id"]),
        "DELETE /files/{id}": lambda: delete(uid, params["id"]),
        "POST /files/{id}/share": lambda: create_share(uid, params["id"], body),
    }
    fn = routes.get(route)
    return fn() if fn else resp(404, {"error": "route not found"})
