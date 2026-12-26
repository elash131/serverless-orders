import json

import boto3
from botocore.exceptions import ClientError

table = boto3.resource("dynamodb").Table("orders")
translate = boto3.client("translate")

LANGUAGES = {"he", "en", "ar", "ru", "fr", "es"}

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


def lambda_handler(event, context):
    """POST /orders/{order_id}/translate with {"target_language": "en"}."""
    claims = event.get("requestContext", {}).get("authorizer", {}).get("claims", {})
    business_id = claims.get("sub")
    if not business_id:
        return build_response(401, {"error": "Unauthorized: Missing verified user identity"})

    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return build_response(400, {"error": "Invalid JSON body"})
    target = body.get("target_language") if isinstance(body, dict) else None
    if not isinstance(target, str) or target not in LANGUAGES:
        return build_response(400, {"error": f"target_language must be one of: {', '.join(sorted(LANGUAGES))}"})

    order_id = (event.get("pathParameters") or {}).get("order_id")
    try:
        item = table.get_item(Key={"order_id": order_id}).get("Item")
        if not item:
            return build_response(404, {"error": "Order not found"})
        if item.get("business_id") != business_id:
            return build_response(403, {"error": "Forbidden: You do not have access to this order"})

        result = translate.translate_text(
            Text=item["product_description"],
            SourceLanguageCode="auto",
            TargetLanguageCode=target,
        )
        return build_response(
            200,
            {
                "order_id": order_id,
                "source_language": result["SourceLanguageCode"],
                "target_language": target,
                "original_text": item["product_description"],
                "translated_text": result["TranslatedText"],
            },
        )
    except ClientError as e:
        print(f"Translate error: {e}")
        return build_response(500, {"error": "Translation failed"})
