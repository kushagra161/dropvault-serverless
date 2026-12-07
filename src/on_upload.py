"""S3 ObjectCreated trigger: verify the uploaded object matches what was declared, then mark it ready.

Rejects (and deletes) uploads whose real size or type differ from the metadata — stops users from
bypassing quota/type checks by uploading something else to the presigned URL.
"""
import os
import urllib.parse

import boto3

FILES_TABLE = os.getenv("FILES_TABLE", "dropvault-files")


def handler(event, _context=None):
    region = os.getenv("AWS_REGION", "ap-south-1")
    s3 = boto3.client("s3", region_name=region)
    tbl = boto3.resource("dynamodb", region_name=region).Table(FILES_TABLE)
    results = []
    for rec in event["Records"]:
        bucket = rec["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(rec["s3"]["object"]["key"])
        parts = key.split("/")
        if len(parts) < 4 or parts[0] != "users":
            continue
        owner, file_id = parts[1], parts[2]
        item = tbl.get_item(Key={"owner": owner, "file_id": file_id}).get("Item")
        head = s3.head_object(Bucket=bucket, Key=key)
        ok = bool(item) and head["ContentLength"] <= int(item["size"]) and \
            head.get("ContentType") == item["content_type"]
        if not ok:
            s3.delete_object(Bucket=bucket, Key=key)
            if item:
                tbl.update_item(Key={"owner": owner, "file_id": file_id},
                                UpdateExpression="SET #s = :s", ExpressionAttributeNames={"#s": "status"},
                                ExpressionAttributeValues={":s": "rejected"})
            results.append((file_id, "rejected"))
            continue
        tbl.update_item(Key={"owner": owner, "file_id": file_id},
                        UpdateExpression="SET #s = :s, #z = :z",
                        ExpressionAttributeNames={"#s": "status", "#z": "size"},
                        ExpressionAttributeValues={":s": "ready", ":z": head["ContentLength"]})
        results.append((file_id, "ready"))
    return {"results": results}
