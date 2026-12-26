#!/usr/bin/env python3
"""Check the deployed orders system. Run in AWS CloudShell (us-east-1):

    python3 scripts/check.py

Creates two temporary Cognito users and a few orders, tests the live API,
and removes everything it created. It changes no existing data or settings.
"""
import hashlib
import io
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request
import zipfile

import boto3
from boto3.dynamodb.conditions import Key

REGION = "us-east-1"
API_NAME = "OrdersAPI"
TABLE = "orders"
GSI = "business_id-creation_date-index"
TOPIC_NAME = "DeletedOrdersNotifications"
# Orders can be typed in Hebrew, so the check saves and reads back a Hebrew name
HEBREW_NAME = "\u05d9\u05e9\u05e8\u05d0\u05dc"
BACKEND = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
FUNCTIONS = {
    "OrdersHandler": "orders_handler.py",
    "NotificationsHandler": "notifications_handler.py",
    "SendDeleteNotification": "send_delete_notification.py",
    "BackupDeletedOrder": "backup_deleted_order.py",
    "GenerateDeletedOrdersReport": "generate_deleted_orders_report.py",
    "ImportOrders": "import_orders.py",
    "ProcessImportedOrder": "process_imported_order.py",
}

session = boto3.Session(region_name=REGION)
results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    line = f"[{'PASS' if ok else 'FAIL'}] {name}"
    print(line + (f"  -> {detail}" if detail and not ok else ""), flush=True)
    return bool(ok)


def fingerprint(source):
    text = "\n".join(line.rstrip() for line in source.strip().splitlines())
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def call(method, url, token=None, body=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = token
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:
        raw = err.read()
        try:
            return err.code, json.loads(raw or b"{}")
        except ValueError:
            return err.code, {"raw": raw.decode("utf-8", "replace")[:200]}


def wait_for_route(url):
    """A new route reaches the API Gateway servers one by one, so wait for 10 good answers in a row.

    Without login a ready route answers 401.
    """
    streak = 0
    for _ in range(90):
        streak = streak + 1 if call("POST", url)[0] == 401 else 0
        if streak == 10:
            return
        time.sleep(2)


def check_table():
    desc = session.client("dynamodb").describe_table(TableName=TABLE)["Table"]
    check("Table key is order_id",
          desc["KeySchema"] == [{"AttributeName": "order_id", "KeyType": "HASH"}])
    index = {i["IndexName"]: i for i in desc.get("GlobalSecondaryIndexes", [])}.get(GSI)
    keys = {k["KeyType"]: k["AttributeName"] for k in index["KeySchema"]} if index else {}
    check("Index by business and creation date",
          keys == {"HASH": "business_id", "RANGE": "creation_date"}, str(keys))
    stream = desc.get("StreamSpecification", {})
    check("Stream keeps the deleted order",
          stream.get("StreamEnabled")
          and stream.get("StreamViewType") in ("OLD_IMAGE", "NEW_AND_OLD_IMAGES"), str(stream))
    return desc.get("LatestStreamArn")


def check_lambdas(stream_arn):
    client = session.client("lambda")
    env = {}
    for name, source_file in FUNCTIONS.items():
        try:
            fn = client.get_function(FunctionName=name)
        except client.exceptions.ResourceNotFoundException:
            check(f"Lambda {name} exists", False, "not found")
            continue
        env[name] = fn["Configuration"].get("Environment", {}).get("Variables", {})
        with urllib.request.urlopen(fn["Code"]["Location"], timeout=30) as resp:
            archive = zipfile.ZipFile(io.BytesIO(resp.read()))
        source = archive.read("lambda_function.py").decode("utf-8")
        with open(os.path.join(BACKEND, source_file), encoding="utf-8") as saved:
            expected = saved.read()
        check(f"Lambda {name} matches the saved code", fingerprint(source) == fingerprint(expected),
              "the code in AWS is different")
    for name in ("SendDeleteNotification", "BackupDeletedOrder"):
        if name not in env:
            continue
        mappings = client.list_event_source_mappings(FunctionName=name)["EventSourceMappings"]
        mapping = next((m for m in mappings if m["EventSourceArn"] == stream_arn), None)
        check(f"{name} trigger is enabled", mapping and mapping["State"] == "Enabled",
              mapping["State"] if mapping else "no trigger on the current stream")
        filters = (mapping or {}).get("FilterCriteria", {}).get("Filters", [])
        check(f"{name} runs only on deletes",
              any(json.loads(f["Pattern"]).get("eventName") == ["REMOVE"] for f in filters),
              "no REMOVE filter")
    mappings = client.list_event_source_mappings(FunctionName="ProcessImportedOrder")["EventSourceMappings"] \
        if "ProcessImportedOrder" in env else []
    check("Import trigger is enabled", any(m["State"] == "Enabled" for m in mappings))
    topics = [t["TopicArn"] for page in session.client("sns").get_paginator("list_topics").paginate()
              for t in page["Topics"]]
    arn = next((t for t in topics if t.endswith(":" + TOPIC_NAME)), None)
    check("SNS topic exists and both Lambdas use it",
          arn and all(env.get(n, {}).get("SNS_TOPIC_ARN") == arn
                      for n in ("NotificationsHandler", "SendDeleteNotification")))
    return env.get("BackupDeletedOrder", {}).get("BUCKET_NAME")


def check_bucket(bucket):
    s3 = session.client("s3")
    try:
        block = s3.get_public_access_block(Bucket=bucket)["PublicAccessBlockConfiguration"]
        check("Bucket blocks public access", all(block.values()), str(block))
    except Exception as err:
        check("Bucket blocks public access", False, str(err))
    try:
        rules = s3.get_bucket_lifecycle_configuration(Bucket=bucket)["Rules"]
    except Exception as err:
        rules = []
        print("   ", err)
    days = {}
    for rule in rules:
        prefix = rule.get("Filter", {}).get("Prefix", rule.get("Prefix"))
        if rule["Status"] == "Enabled":
            days[prefix] = rule.get("Expiration", {}).get("Days")
    check("Backups expire after 30 days", days.get("backups/") == 30, str(days))
    check("Reports expire after 365 days", days.get("reports/") == 365, str(days))


def find_api():
    client = session.client("apigateway")
    api = next((a for a in client.get_rest_apis(limit=500)["items"] if a["name"] == API_NAME), None)
    if not api:
        return None, None
    auth = client.get_authorizers(restApiId=api["id"])["items"]
    pool_arn = next((a["providerARNs"][0] for a in auth if a.get("providerARNs")), "")
    return f"https://{api['id']}.execute-api.{REGION}.amazonaws.com/prod", pool_arn.split("/")[-1]


class TempUsers:
    """Two throwaway users. Passwords are random and never printed."""

    def __init__(self, pool_id):
        self.idp = session.client("cognito-idp")
        self.pool_id = pool_id
        self.users = []
        clients = self.idp.list_user_pool_clients(UserPoolId=pool_id, MaxResults=60)["UserPoolClients"]
        self.client_id = clients[0]["ClientId"]

    def create(self, label):
        email = f"check-{label}-{secrets.token_hex(4)}@example.com"
        password = "Aa1!" + secrets.token_urlsafe(16)
        self.idp.admin_create_user(
            UserPoolId=self.pool_id, Username=email, MessageAction="SUPPRESS",
            UserAttributes=[{"Name": "email", "Value": email},
                            {"Name": "email_verified", "Value": "true"}])
        self.users.append(email)
        self.idp.admin_set_user_password(
            UserPoolId=self.pool_id, Username=email, Password=password, Permanent=True)
        tokens = self.idp.initiate_auth(
            ClientId=self.client_id, AuthFlow="USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": email, "PASSWORD": password})["AuthenticationResult"]
        attrs = self.idp.admin_get_user(UserPoolId=self.pool_id, Username=email)["UserAttributes"]
        sub = next(a["Value"] for a in attrs if a["Name"] == "sub")
        return {"token": tokens["IdToken"], "sub": sub, "email": email}

    def cleanup(self):
        for email in self.users:
            self.idp.admin_delete_user(UserPoolId=self.pool_id, Username=email)


def check_api(base, a, b, bucket):
    orders_url = f"{base}/orders"
    wait_for_route(f"{base}/orders/import")
    wait_for_route(f"{base}/reports/deleted-orders")
    status, _ = call("GET", orders_url)
    check("Request without login is refused", status == 401, str(status))

    payload = {"customer_name": HEBREW_NAME, "product_description": "Chocolate cake", "price": 120.5, "currency": "USD",
               "business_id": b["sub"], "business_email": b["email"]}
    status, body = call("POST", orders_url, a["token"], payload)
    first = body.get("order", {})
    if not check("Create order", status == 201 and first.get("order_id"), f"{status} {body}"):
        return
    check("Business comes from the login, not from the request",
          first["business_id"] == a["sub"] and first["business_email"] == a["email"])
    time.sleep(1.2)
    status, body = call("POST", orders_url, a["token"], {**payload, "price": 10})
    second = body.get("order", {})
    url = f"{orders_url}/{first['order_id']}"

    status, body = call("GET", url, a["token"])
    check("Get one order", status == 200 and body.get("order", {}).get("customer_name") == HEBREW_NAME,
          f"{status} {body}")
    check("Order keeps its currency", body.get("order", {}).get("currency") == "USD", str(body))
    listed = []
    for _ in range(5):  # the index is updated a moment after the write
        status, body = call("GET", orders_url, a["token"])
        listed = [o["order_id"] for o in body.get("orders", [])]
        if len(listed) == 2:
            break
        time.sleep(1)
    check("List orders, newest first", listed == [second.get("order_id"), first["order_id"]], str(listed))
    status, body = call("PUT", url, a["token"], {"price": 99})
    updated = body.get("order", {})
    check("Update order", status == 200 and updated.get("price") == 99
          and updated.get("last_modified_date", "") > first["last_modified_date"], f"{status} {body}")
    status, body = call("POST", orders_url, a["token"], {"customer_name": "x"})
    check("Incomplete order is refused", status == 400, str(status))
    status, body = call("PUT", url, a["token"], {"currency": "XXX"})
    check("Unknown currency is refused", status == 400, str(status))
    wrong = [{**payload, "customer_name": 5}, {**payload, "product_description": ["x"]},
             {**payload, "price": "Infinity"}, {**payload, "price": "1e200"}, [], "text"]
    codes = [call("POST", orders_url, a["token"], item)[0] for item in wrong]
    check("Create refuses values of the wrong type", set(codes) == {400}, str(codes))
    codes = [call("PUT", url, a["token"], item)[0] for item in wrong]
    check("Update refuses values of the wrong type", set(codes) == {400}, str(codes))
    codes = [call("POST", f"{base}/orders/import", a["token"], item)[0] for item in ([], {"csv": 5}, {"csv": ""})]
    check("Import refuses a request without a file", set(codes) == {400}, str(codes))

    answers = [call("GET", url, b["token"]), call("PUT", url, b["token"], {"price": 1}),
               call("DELETE", url, b["token"])]
    check("Another business cannot read, update or delete it",
          all(code == 403 and body.get("error", "").startswith("Forbidden") for code, body in answers),
          str(answers))
    status, body = call("GET", orders_url, b["token"])
    check("Another business does not see it in the list", status == 200 and body.get("count") == 0,
          f"{status} {body}")
    status, body = call("GET", f"{base}/notifications/status", a["token"])
    check("Notification status works", status == 200 and body.get("status") == "NOT_SUBSCRIBED",
          f"{status} {body}")

    status, body = call("DELETE", url, a["token"])
    check("Delete order", status == 200, f"{status} {body}")
    check("Deleted order is gone", call("GET", url, a["token"])[0] == 404)

    s3 = session.client("s3")
    key, text = f"backups/{a['sub']}/{first['order_id']}.txt", ""
    print("... waiting for the backup file (up to 4 minutes)", flush=True)
    for _ in range(80):
        found = s3.list_objects_v2(Bucket=bucket, Prefix=key).get("KeyCount", 0)
        if found:
            text = s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8")
            break
        time.sleep(3)
    check("Backup file was created without a subscription",
          a["sub"] in text and HEBREW_NAME in text and "currency: USD" in text, "no file after 4 minutes")
    check("Notification Lambda ran for the delete", notification_logged(first["order_id"]),
          "no log line found")


    check_import(base, a, b)
    check_report(base, a, 1, "Report with the deleted order")
    check_report(base, b, 0, "Another business gets an empty report")


def check_import(base, a, b):
    text = "customer_name,product_description,price,currency\nDana,\"Cake, large\",50,EUR\nYossi,Cookies,abc,\nRon,Bread,12.5,\n"
    status, body = call("POST", f"{base}/orders/import", a["token"], {"csv": text})
    ids = set(body.get("order_ids", []))
    check("Import a file (SQS)", status == 202 and len(ids) == 2, f"{status} {body}")
    check("Import reports the bad line", body.get("rejected_lines") == [3], str(body))
    saved = []
    for _ in range(40):  # a new trigger can take a minute or two to start
        orders = call("GET", f"{base}/orders", a["token"])[1].get("orders", [])
        saved = [o for o in orders if o["order_id"] in ids]
        if ids and len(saved) == len(ids):
            break
        time.sleep(3)
    check("Imported orders were saved from the queue",
          sorted((o["product_description"], o["currency"]) for o in saved)
          == [("Bread", "ILS"), ("Cake, large", "EUR")], f"{len(saved)} saved")
    check("Another business does not see the imported orders",
          call("GET", f"{base}/orders", b["token"])[1].get("count") == 0)


def check_report(base, user, expected, name):
    status, body = call("POST", f"{base}/reports/deleted-orders", user["token"])
    ok = status == 200 and body.get("deleted_orders_count") == expected
    detail = f"{status} {body.get('error') or body.get('deleted_orders_count')}"
    if ok:
        try:
            with urllib.request.urlopen(body["download_url"], timeout=30) as resp:
                ok = resp.read(4) == b"%PDF"
        except urllib.error.URLError as err:
            ok, detail = False, f"download failed: {err}"
    check(name, ok, detail)


def notification_logged(order_id):
    logs = session.client("logs")
    start = int((time.time() - 900) * 1000)
    for _ in range(8):
        try:
            pages = logs.get_paginator("filter_log_events").paginate(
                logGroupName="/aws/lambda/SendDeleteNotification", startTime=start,
                filterPattern=f'"Published delete notification for order {order_id}"')
            if any(page["events"] for page in pages):
                return True
        except logs.exceptions.ResourceNotFoundException:
            pass
        time.sleep(4)
    return False


def cleanup(users, subs, bucket):
    table = session.resource("dynamodb").Table(TABLE)
    for sub in subs:
        left = table.query(IndexName=GSI, KeyConditionExpression=Key("business_id").eq(sub))["Items"]
        for item in left:
            table.delete_item(Key={"order_id": item["order_id"]})
        if left:
            time.sleep(15)  # deleting also writes a backup, which is removed below
        if bucket:
            s3 = session.client("s3")
            for prefix in (f"backups/{sub}/", f"reports/{sub}/"):
                for obj in s3.list_objects_v2(Bucket=bucket, Prefix=prefix).get("Contents", []):
                    s3.delete_object(Bucket=bucket, Key=obj["Key"])
    users.cleanup()
    print("... temporary users, orders and files removed")


def main():
    print("Account:", session.client("sts").get_caller_identity()["Account"])
    try:
        stream_arn = check_table()
    except Exception as err:
        check("Table orders exists", False, str(err))
        stream_arn = None
    bucket = check_lambdas(stream_arn)
    if bucket:
        check_bucket(bucket)
    else:
        check("Backup Lambda has a bucket name", False)
    base, pool_id = find_api()
    if check("API and its Cognito authorizer exist", base and pool_id) and bucket:
        users, subs = TempUsers(pool_id), []
        try:
            a = users.create("a")
            subs.append(a["sub"])
            b = users.create("b")
            subs.append(b["sub"])
            check("Sign in with email and password", True)
            check_api(base, a, b, bucket)
        except Exception as err:
            check("Live test finished", False, f"{type(err).__name__}: {err}")
        finally:
            cleanup(users, subs, bucket)
    failed = [name for name, ok in results if not ok]
    print(f"\nRESULT: {len(results) - len(failed)} passed, {len(failed)} failed")
    for name in failed:
        print("  FAILED:", name)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
