import os
import boto3
from boto3.dynamodb.types import TypeDeserializer

sns = boto3.client("sns")
deserializer = TypeDeserializer()
SNS_TOPIC_ARN = os.environ["SNS_TOPIC_ARN"]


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
        order_id = str(order.get("order_id", "N/A"))

        if not business_id:
            print(f"Skipping record without business_id: {order_id}")
            continue

        subject = f"Order Deleted: {order_id}"
        message = (
            "An order from your business has been deleted.\n\n"
            "Deleted Order Details:\n"
            "----------------------------------------\n"
            f"Order ID: {order_id}\n"
            f"Customer Name: {order.get('customer_name', 'N/A')}\n"
            f"Product Description: {order.get('product_description', 'N/A')}\n"
            f"Price: {order.get('price', 'N/A')} {order.get('currency', 'ILS')}\n"
            f"Created At: {order.get('creation_date', 'N/A')}\n"
            f"Last Modified: {order.get('last_modified_date', 'N/A')}\n"
            f"Business Email: {order.get('business_email', 'N/A')}\n"
            "----------------------------------------\n"
        )

        sns.publish(
            TopicArn=SNS_TOPIC_ARN,
            Subject=subject[:100],
            Message=message,
            MessageAttributes={
                "business_id": {
                    "DataType": "String",
                    "StringValue": business_id,
                }
            },
        )
        print(f"Published delete notification for order {order_id} (business {business_id})")

    return {"statusCode": 200}
