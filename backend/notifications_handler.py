import json
import os
import boto3
from botocore.exceptions import ClientError

sns = boto3.client("sns")
SNS_TOPIC_ARN = os.environ["SNS_TOPIC_ARN"]

CORS_HEADERS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type,Authorization",
    "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
}


def build_response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": CORS_HEADERS,
        "body": json.dumps(body),
    }


def get_authenticated_user(event):
    """Extract verified business_id (sub) and business_email from Cognito JWT claims."""
    claims = (
        event.get("requestContext", {})
        .get("authorizer", {})
        .get("claims", {})
    )
    return claims.get("sub"), claims.get("email")


def find_user_subscriptions(email):
    """Return all SNS subscriptions on our topic matching the user's email."""
    matches = []
    next_token = None
    target = email.strip().lower()

    while True:
        kwargs = {"TopicArn": SNS_TOPIC_ARN}
        if next_token:
            kwargs["NextToken"] = next_token

        resp = sns.list_subscriptions_by_topic(**kwargs)
        for sub in resp.get("Subscriptions", []):
            if (
                sub.get("Protocol") == "email"
                and (sub.get("Endpoint") or "").strip().lower() == target
            ):
                matches.append(sub)

        next_token = resp.get("NextToken")
        if not next_token:
            break

    return matches


def get_status(email):
    matches = find_user_subscriptions(email)

    for sub in matches:
        arn = sub.get("SubscriptionArn", "")
        if arn.startswith("arn:"):
            return build_response(
                200,
                {
                    "status": "SUBSCRIBED",
                    "email": email,
                    "message": "Subscribed to deleted-order email notifications.",
                },
            )

    for sub in matches:
        if sub.get("SubscriptionArn") == "PendingConfirmation":
            return build_response(
                200,
                {
                    "status": "PENDING_CONFIRMATION",
                    "email": email,
                    "message": "Confirmation email sent. Please confirm via your inbox.",
                },
            )

    return build_response(
        200,
        {
            "status": "NOT_SUBSCRIBED",
            "email": email,
            "message": "Not subscribed to notifications.",
        },
    )


def subscribe_user(business_id, email):
    matches = find_user_subscriptions(email)
    filter_policy = json.dumps({"business_id": [business_id]})

    # If already confirmed, make sure the filter policy is attached and return success
    for sub in matches:
        arn = sub.get("SubscriptionArn", "")
        if arn.startswith("arn:"):
            sns.set_subscription_attributes(
                SubscriptionArn=arn,
                AttributeName="FilterPolicy",
                AttributeValue=filter_policy,
            )
            return build_response(
                200,
                {
                    "status": "SUBSCRIBED",
                    "email": email,
                    "message": "You are already subscribed to notifications.",
                },
            )

    # Create subscription (or resend confirmation email if pending) with business_id filter
    sns.subscribe(
        TopicArn=SNS_TOPIC_ARN,
        Protocol="email",
        Endpoint=email,
        Attributes={"FilterPolicy": filter_policy},
    )

    return build_response(
        200,
        {
            "status": "PENDING_CONFIRMATION",
            "email": email,
            "message": f"Confirmation email sent to {email}. Click 'Confirm subscription' in your inbox to activate alerts.",
        },
    )


def unsubscribe_user(email):
    matches = find_user_subscriptions(email)
    confirmed_arns = [
        sub["SubscriptionArn"]
        for sub in matches
        if sub.get("SubscriptionArn", "").startswith("arn:")
    ]

    if confirmed_arns:
        for arn in confirmed_arns:
            sns.unsubscribe(SubscriptionArn=arn)
        return build_response(
            200,
            {
                "status": "NOT_SUBSCRIBED",
                "email": email,
                "message": "Successfully unsubscribed from deleted-order notifications.",
            },
        )

    if any(sub.get("SubscriptionArn") == "PendingConfirmation" for sub in matches):
        return build_response(
            200,
            {
                "status": "PENDING_CONFIRMATION",
                "email": email,
                "message": "Your subscription was never confirmed, so you will not receive notifications. AWS will automatically remove the pending request.",
            },
        )

    return build_response(
        200,
        {
            "status": "NOT_SUBSCRIBED",
            "email": email,
            "message": "You are not currently subscribed.",
        },
    )


def lambda_handler(event, context):
    http_method = event.get("httpMethod", "")
    path = (event.get("path") or "").rstrip("/")

    if http_method == "OPTIONS":
        return build_response(200, {})

    business_id, business_email = get_authenticated_user(event)
    if not business_id or not business_email:
        return build_response(401, {"error": "Unauthorized: Missing verified user identity"})

    try:
        if http_method == "GET" and path.endswith("/notifications/status"):
            return get_status(business_email)
        elif http_method == "POST" and path.endswith("/notifications/subscribe"):
            return subscribe_user(business_id, business_email)
        elif http_method == "POST" and path.endswith("/notifications/unsubscribe"):
            return unsubscribe_user(business_email)
        else:
            return build_response(404, {"error": "Endpoint not found"})
    except ClientError as e:
        print(f"SNS ClientError: {e}")
        return build_response(500, {"error": "Notification service error"})
    except Exception as e:
        print(f"Unhandled error: {e}")
        return build_response(500, {"error": "Internal server error"})
