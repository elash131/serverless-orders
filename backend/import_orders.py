import csv
import io
import json
import os
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import boto3

sqs = boto3.client("sqs")
IMPORT_QUEUE_URL = os.environ["IMPORT_QUEUE_URL"]
MAX_ROWS = 200

# Accepted column titles -> order field
COLUMNS = {
    "customer_name": "customer_name",
    "שם הלקוח": "customer_name",
    "product_description": "product_description",
    "תיאור המוצר": "product_description",
    "price": "price",
    "מחיר": "price",
}
FIELDS = ("customer_name", "product_description", "price")

CORS_HEADERS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type,Authorization",
    "Access-Control-Allow-Methods": "POST,OPTIONS",
}


def build_response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": CORS_HEADERS,
        "body": json.dumps(body, ensure_ascii=False),
    }


def parse_csv(text):
    """Return (rows, error). Each row is (line number, {field: value})."""
    text = text.lstrip("\ufeff").strip()
    header = text.split("\n", 1)[0]
    delimiter = max(",;\t", key=header.count)
    rows = [(number, row) for number, row in
            enumerate(csv.reader(io.StringIO(text), delimiter=delimiter), start=1) if any(c.strip() for c in row)]
    names = [COLUMNS.get(title.strip()) for title in rows[0][1]] if rows else []
    if any(field not in names for field in FIELDS):
        return None, "The first line must have the columns customer_name, product_description, price"
    if len(rows) == 1:
        return None, "The file has no orders"
    if len(rows) - 1 > MAX_ROWS:
        return None, f"A file can have up to {MAX_ROWS} orders"
    return [(number, {name: value.strip() for name, value in zip(names, row) if name})
            for number, row in rows[1:]], None


def valid_order(row):
    try:
        price = Decimal(row.get("price", ""))
    except InvalidOperation:
        return False
    return bool(row.get("customer_name") and row.get("product_description")
                and price.is_finite() and price >= 0)


def lambda_handler(event, context):
    """POST /orders/import with {"csv": "..."}. Queues every valid row and returns at once."""
    claims = event.get("requestContext", {}).get("authorizer", {}).get("claims", {})
    business_id, business_email = claims.get("sub"), claims.get("email")
    if not business_id or not business_email:
        return build_response(401, {"error": "Unauthorized: Missing verified user identity"})

    try:
        text = json.loads(event.get("body") or "{}").get("csv")
    except (json.JSONDecodeError, AttributeError):
        text = None
    if not isinstance(text, str):
        return build_response(400, {"error": "Send a JSON body with a csv field"})
    try:
        rows, error = parse_csv(text)
    except csv.Error as e:
        rows, error = None, f"Invalid CSV: {e}"
    if error:
        return build_response(400, {"error": error})

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    orders = [
        {
            "order_id": str(uuid.uuid4()),
            # The business always comes from the verified Cognito token
            "business_id": business_id,
            "business_email": business_email,
            **{field: row[field] for field in FIELDS},
            "creation_date": now_iso,
            "last_modified_date": now_iso,
        }
        for _, row in rows if valid_order(row)
    ]
    rejected = [number for number, row in rows if not valid_order(row)]

    queued = []
    try:
        for start in range(0, len(orders), 10):  # SQS takes up to 10 messages per call
            batch = orders[start:start + 10]
            result = sqs.send_message_batch(
                QueueUrl=IMPORT_QUEUE_URL,
                Entries=[{"Id": str(i), "MessageBody": json.dumps(order, ensure_ascii=False)}
                         for i, order in enumerate(batch)],
            )
            queued += [batch[int(entry["Id"])]["order_id"] for entry in result.get("Successful", [])]
    except Exception as e:
        print(f"Error queueing orders: {e}")
    if len(queued) < len(orders):
        print(f"Queued only {len(queued)} of {len(orders)} orders")
        if not queued:
            return build_response(500, {"error": "Failed to queue the orders"})

    return build_response(
        202,
        {
            "order_ids": queued,
            "queued": len(queued),
            "not_queued": len(orders) - len(queued),
            "rejected_lines": rejected,
        },
    )
