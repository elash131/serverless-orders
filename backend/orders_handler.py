import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table("orders")
GSI_NAME = "business_id-creation_date-index"
CURRENCIES = ("ILS", "USD", "EUR")  # the first one is the default
MAX_PRICE = 10 ** 12

CORS_HEADERS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type,Authorization",
    "Access-Control-Allow-Methods": "GET,POST,PUT,DELETE,OPTIONS",
}


def decimal_default(obj):
    if isinstance(obj, Decimal):
        return int(obj) if obj % 1 == 0 else float(obj)
    raise TypeError


def build_response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": CORS_HEADERS,
        "body": json.dumps(body, default=decimal_default),
    }


def get_authenticated_user(event):
    """Extract verified business_id (sub) and business_email from Cognito JWT claims."""
    claims = (
        event.get("requestContext", {})
        .get("authorizer", {})
        .get("claims", {})
    )
    business_id = claims.get("sub")
    business_email = claims.get("email")
    return business_id, business_email


def parse_body(event):
    """Return the JSON object from the request, or None if it is not one."""
    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return None
    return body if isinstance(body, dict) else None


def parse_text(raw_text):
    return raw_text.strip() if isinstance(raw_text, str) else ""


def parse_price(raw_price):
    try:
        price = Decimal(str(raw_price))
        # Infinity, or more digits than DynamoDB can store, is not a price
        if not price.is_finite() or not 0 <= price <= MAX_PRICE or price.as_tuple().exponent < -20:
            return None
        return price
    except (InvalidOperation, TypeError, ValueError):
        return None


def parse_currency(raw_currency):
    currency = str(raw_currency).strip().upper()
    return currency if currency in CURRENCIES else None


def create_order(event, business_id, business_email):
    body = parse_body(event)
    if body is None:
        return build_response(400, {"error": "Invalid JSON body"})

    customer_name = parse_text(body.get("customer_name"))
    product_description = parse_text(body.get("product_description"))
    price = parse_price(body.get("price"))

    if not customer_name or not product_description or price is None:
        return build_response(
            400,
            {
                "error": "customer_name, product_description, and a non-negative price are required."
            },
        )

    currency = parse_currency(body.get("currency", CURRENCIES[0]))
    if currency is None:
        return build_response(400, {"error": "currency must be ILS, USD, or EUR"})

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    order_id = str(uuid.uuid4())

    # business_id and business_email always come from the verified Cognito token
    item = {
        "order_id": order_id,
        "business_id": business_id,
        "business_email": business_email,
        "customer_name": customer_name,
        "product_description": product_description,
        "price": price,
        "currency": currency,
        "creation_date": now_iso,
        "last_modified_date": now_iso,
    }

    table.put_item(Item=item)
    return build_response(201, {"message": "Order created successfully", "order": item})


def list_orders(event, business_id):
    query_params = event.get("queryStringParameters") or {}
    sort_order = (query_params.get("sort") or "desc").lower()
    scan_forward = sort_order == "asc"

    items = []
    query_kwargs = {
        "IndexName": GSI_NAME,
        "KeyConditionExpression": Key("business_id").eq(business_id),
        "ScanIndexForward": scan_forward,
    }

    while True:
        resp = table.query(**query_kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            break
        query_kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    return build_response(200, {"orders": items, "count": len(items), "currencies": CURRENCIES})


def get_order(order_id, business_id):
    resp = table.get_item(Key={"order_id": order_id})
    item = resp.get("Item")

    if not item:
        return build_response(404, {"error": "Order not found"})

    if item.get("business_id") != business_id:
        return build_response(
            403, {"error": "Forbidden: You do not have access to this order"}
        )

    return build_response(200, {"order": item})


def update_order(event, order_id, business_id):
    body = parse_body(event)
    if body is None:
        return build_response(400, {"error": "Invalid JSON body"})

    update_parts = []
    expr_values = {":bid": business_id}

    if "customer_name" in body:
        customer_name = parse_text(body.get("customer_name"))
        if not customer_name:
            return build_response(400, {"error": "customer_name must be non-empty text"})
        update_parts.append("customer_name = :cn")
        expr_values[":cn"] = customer_name

    if "product_description" in body:
        product_description = parse_text(body.get("product_description"))
        if not product_description:
            return build_response(400, {"error": "product_description must be non-empty text"})
        update_parts.append("product_description = :pd")
        expr_values[":pd"] = product_description

    if "price" in body:
        price = parse_price(body.get("price"))
        if price is None:
            return build_response(400, {"error": "price must be a non-negative number"})
        update_parts.append("price = :p")
        expr_values[":p"] = price

    if "currency" in body:
        currency = parse_currency(body.get("currency"))
        if currency is None:
            return build_response(400, {"error": "currency must be ILS, USD, or EUR"})
        update_parts.append("currency = :c")
        expr_values[":c"] = currency

    if not update_parts:
        return build_response(
            400,
            {
                "error": "Provide at least one field to update: customer_name, product_description, price, or currency."
            },
        )

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    update_parts.append("last_modified_date = :lmd")
    expr_values[":lmd"] = now_iso

    try:
        resp = table.update_item(
            Key={"order_id": order_id},
            UpdateExpression="SET " + ", ".join(update_parts),
            ConditionExpression="attribute_exists(order_id) AND business_id = :bid",
            ExpressionAttributeValues=expr_values,
            ReturnValues="ALL_NEW",
        )
        return build_response(
            200, {"message": "Order updated successfully", "order": resp["Attributes"]}
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            existing = table.get_item(Key={"order_id": order_id}).get("Item")
            if not existing:
                return build_response(404, {"error": "Order not found"})
            return build_response(
                403, {"error": "Forbidden: You cannot update another business's order"}
            )
        raise


def delete_order(order_id, business_id):
    try:
        table.delete_item(
            Key={"order_id": order_id},
            ConditionExpression="attribute_exists(order_id) AND business_id = :bid",
            ExpressionAttributeValues={":bid": business_id},
        )
        return build_response(
            200, {"message": "Order deleted successfully", "order_id": order_id}
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            existing = table.get_item(Key={"order_id": order_id}).get("Item")
            if not existing:
                return build_response(404, {"error": "Order not found"})
            return build_response(
                403, {"error": "Forbidden: You cannot delete another business's order"}
            )
        raise


def lambda_handler(event, context):
    http_method = event.get("httpMethod", "")

    if http_method == "OPTIONS":
        return build_response(200, {})

    business_id, business_email = get_authenticated_user(event)
    if not business_id or not business_email:
        return build_response(401, {"error": "Unauthorized: Missing verified user identity"})

    path_params = event.get("pathParameters") or {}
    order_id = path_params.get("order_id")

    try:
        if http_method == "POST" and not order_id:
            return create_order(event, business_id, business_email)
        elif http_method == "GET" and not order_id:
            return list_orders(event, business_id)
        elif http_method == "GET" and order_id:
            return get_order(order_id, business_id)
        elif http_method == "PUT" and order_id:
            return update_order(event, order_id, business_id)
        elif http_method == "DELETE" and order_id:
            return delete_order(order_id, business_id)
        else:
            return build_response(405, {"error": "Method not allowed"})
    except Exception as e:
        print(f"Unhandled error: {e}")
        return build_response(500, {"error": "Internal server error"})
