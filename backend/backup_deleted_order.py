import os
from datetime import datetime, timezone
import boto3
from boto3.dynamodb.types import TypeDeserializer

s3 = boto3.client("s3")
deserializer = TypeDeserializer()
BUCKET_NAME = os.environ["BUCKET_NAME"]


def deserialize_image(image):
    return {k: deserializer.deserialize(v) for k, v in image.items()}


def lambda_handler(event, context):
    for record in event.get("Records", []):
        if record.get("eventName") != "REMOVE":
            continue

        old_image = record.get("dynamodb", {}).get("OldImage")
        if not old_image:
            continue

        order = deserialize_image(old_image)
        business_id = str(order.get("business_id", ""))
        order_id = str(order.get("order_id", ""))

        if not business_id or not order_id:
            print("Skipping record missing business_id or order_id")
            continue

        deleted_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        backup_content = (
            f"order_id: {order_id}\n"
            f"business_id: {business_id}\n"
            f"business_email: {order.get('business_email', 'N/A')}\n"
            f"customer_name: {order.get('customer_name', 'N/A')}\n"
            f"product_description: {order.get('product_description', 'N/A')}\n"
            f"price: {order.get('price', 'N/A')}\n"
            f"creation_date: {order.get('creation_date', 'N/A')}\n"
            f"last_modified_date: {order.get('last_modified_date', 'N/A')}\n"
            f"deleted_at: {deleted_at}\n"
        )

        s3_key = f"backups/{business_id}/{order_id}.txt"

        s3.put_object(
            Bucket=BUCKET_NAME,
            Key=s3_key,
            Body=backup_content.encode("utf-8"),
            ContentType="text/plain; charset=utf-8",
        )
        print(f"Saved backup to s3://{BUCKET_NAME}/{s3_key}")

    return {"statusCode": 200}
