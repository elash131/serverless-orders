import json
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError

table = boto3.resource("dynamodb").Table("orders")


def save_order(order):
    order["price"] = Decimal(order["price"])
    try:
        # SQS can deliver a message twice; the condition keeps one order per message
        table.put_item(Item=order, ConditionExpression="attribute_not_exists(order_id)")
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise


def lambda_handler(event, context):
    """Save queued orders. Only failed messages return to the queue, and after 3 tries go to the DLQ."""
    failures = []
    for record in event.get("Records", []):
        try:
            save_order(json.loads(record["body"]))
        except Exception as e:
            print(f"Failed message {record['messageId']}: {e}")
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}
