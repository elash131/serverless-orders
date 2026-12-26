#!/usr/bin/env python3
"""Deploy the orders system to the current AWS account. Run in AWS CloudShell (us-east-1):

    python3 deploy.py

Safe to run again: it creates what is missing and updates the Lambda code. It never deletes
a resource. The same command sets up the main account and the backup account.

    python3 deploy.py --triggers

only switches the triggers back on.
"""
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import zipfile

import boto3
from botocore.exceptions import ClientError

REGION = "us-east-1"
ROOT = os.path.dirname(os.path.abspath(__file__))
TABLE, GSI = "orders", "business_id-creation_date-index"
TOPIC = "DeletedOrdersNotifications"
IMPORT_QUEUE, IMPORT_DLQ = "OrdersImportQueue", "OrdersImportDLQ"
APP_CLIENT = "orders-web-app"
VERIFICATION_SUBJECT = "Your Order Management verification code"
API, AUTHORIZER, STAGE = "OrdersAPI", "CognitoOrdersAuthorizer", "prod"
LAYER = "fpdf2-layer"
LAYER_PACKAGES = ["fpdf2==2.9.0", "uharfbuzz==0.57.0"]
RUNTIME = "python3.12"

# Lambda name -> source file in backend/, timeout in seconds
FUNCTIONS = {
    "OrdersHandler": ("orders_handler.py", 10),
    "NotificationsHandler": ("notifications_handler.py", 10),
    "SendDeleteNotification": ("send_delete_notification.py", 10),
    "BackupDeletedOrder": ("backup_deleted_order.py", 10),
    "GenerateDeletedOrdersReport": ("generate_deleted_orders_report.py", 30),
    "ImportOrders": ("import_orders.py", 20),
    "ProcessImportedOrder": ("process_imported_order.py", 10),
}
ROUTES = [
    ("POST", "/orders", "OrdersHandler"),
    ("GET", "/orders", "OrdersHandler"),
    ("GET", "/orders/{order_id}", "OrdersHandler"),
    ("PUT", "/orders/{order_id}", "OrdersHandler"),
    ("DELETE", "/orders/{order_id}", "OrdersHandler"),
    ("POST", "/orders/import", "ImportOrders"),
    ("GET", "/notifications/status", "NotificationsHandler"),
    ("POST", "/notifications/subscribe", "NotificationsHandler"),
    ("POST", "/notifications/unsubscribe", "NotificationsHandler"),
    ("POST", "/reports/deleted-orders", "GenerateDeletedOrdersReport"),
]
CORS_ALLOW_HEADERS = "'Content-Type,Authorization'"

session = boto3.Session(region_name=REGION)
lam = session.client("lambda")
apigw = session.client("apigateway")


def say(text):
    print("-", text, flush=True)


def ensure_table():
    ddb = session.client("dynamodb")
    try:
        ddb.describe_table(TableName=TABLE)
        say(f"Table {TABLE}: exists")
    except ddb.exceptions.ResourceNotFoundException:
        ddb.create_table(
            TableName=TABLE,
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": name, "AttributeType": "S"}
                                  for name in ("order_id", "business_id", "creation_date")],
            KeySchema=[{"AttributeName": "order_id", "KeyType": "HASH"}],
            GlobalSecondaryIndexes=[{
                "IndexName": GSI,
                "KeySchema": [{"AttributeName": "business_id", "KeyType": "HASH"},
                              {"AttributeName": "creation_date", "KeyType": "RANGE"}],
                "Projection": {"ProjectionType": "ALL"}}],
            StreamSpecification={"StreamEnabled": True, "StreamViewType": "OLD_IMAGE"})
        say(f"Table {TABLE}: created")
    ddb.get_waiter("table_exists").wait(TableName=TABLE)
    table = ddb.describe_table(TableName=TABLE)["Table"]
    if not table.get("StreamSpecification", {}).get("StreamEnabled"):
        ddb.update_table(TableName=TABLE, StreamSpecification={
            "StreamEnabled": True, "StreamViewType": "OLD_IMAGE"})
        ddb.get_waiter("table_exists").wait(TableName=TABLE)
        table = ddb.describe_table(TableName=TABLE)["Table"]
    return table["LatestStreamArn"]


def ensure_bucket(account):
    """Keep the bucket the backup Lambda already uses; otherwise create one for this account."""
    s3 = session.client("s3")
    try:
        config = lam.get_function_configuration(FunctionName="BackupDeletedOrder")
        bucket = config.get("Environment", {}).get("Variables", {}).get("BUCKET_NAME")
    except lam.exceptions.ResourceNotFoundException:
        bucket = None
    bucket = bucket or f"orders-system-storage-{account}"
    if bucket in [b["Name"] for b in s3.list_buckets()["Buckets"]]:
        say(f"Bucket {bucket}: exists")
    else:
        s3.create_bucket(Bucket=bucket)
        say(f"Bucket {bucket}: created")
    s3.put_public_access_block(Bucket=bucket, PublicAccessBlockConfiguration={
        "BlockPublicAcls": True, "IgnorePublicAcls": True,
        "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
    s3.put_bucket_lifecycle_configuration(Bucket=bucket, LifecycleConfiguration={"Rules": [
        {"ID": f"expire-{prefix}-{days}-days", "Status": "Enabled",
         "Filter": {"Prefix": f"{prefix}/"}, "Expiration": {"Days": days}}
        for prefix, days in (("backups", 30), ("reports", 365))]})
    return bucket


def find_api():
    return next((a for a in apigw.get_rest_apis(limit=500)["items"] if a["name"] == API), None)


def ensure_user_pool(api):
    """Keep the pool the API already trusts; otherwise create one."""
    idp = session.client("cognito-idp")
    pool_id = None
    if api:
        for auth in apigw.get_authorizers(restApiId=api["id"])["items"]:
            if auth.get("providerARNs"):
                pool_id = auth["providerARNs"][0].split("/")[-1]
    if not pool_id:
        pools = idp.list_user_pools(MaxResults=60)["UserPools"]
        pool_id = next((p["Id"] for p in pools if p["Name"] == APP_CLIENT), None)
    if pool_id:
        say(f"User pool {pool_id}: exists")
    else:
        pool_id = idp.create_user_pool(
            PoolName=APP_CLIENT, UsernameAttributes=["email"], AutoVerifiedAttributes=["email"],
            Schema=[{"Name": "email", "AttributeDataType": "String", "Required": True, "Mutable": True}],
        )["UserPool"]["Id"]
        say(f"User pool {pool_id}: created")
    clients = idp.list_user_pool_clients(UserPoolId=pool_id, MaxResults=60)["UserPoolClients"]
    client_id = next((c["ClientId"] for c in clients if c["ClientName"] == APP_CLIENT), None)
    if not client_id:
        client_id = idp.create_user_pool_client(
            UserPoolId=pool_id, ClientName=APP_CLIENT, GenerateSecret=False,
            ExplicitAuthFlows=["ALLOW_USER_PASSWORD_AUTH", "ALLOW_USER_SRP_AUTH",
                               "ALLOW_REFRESH_TOKEN_AUTH"],
            PreventUserExistenceErrors="ENABLED")["UserPoolClient"]["ClientId"]
    ensure_verification_email(idp, pool_id)
    pool_arn = idp.describe_user_pool(UserPoolId=pool_id)["UserPool"]["Arn"]
    return pool_arn, client_id


def pool_settings(idp, pool_id):
    """Every setting of the pool that an update can change, except the verification email text."""
    pool = idp.describe_user_pool(UserPoolId=pool_id)["UserPool"]
    fields = idp.meta.service_model.operation_model("UpdateUserPool").input_shape.members
    settings = {name: pool[name] for name in fields if name in pool}
    # The same text also appears in these two older fields
    settings.pop("EmailVerificationMessage", None)
    settings.pop("EmailVerificationSubject", None)
    # Replaced by TemporaryPasswordValidityDays in the password policy; Cognito refuses both
    settings.get("AdminCreateUserConfig", {}).pop("UnusedAccountValidityDays", None)
    template = settings.pop("VerificationMessageTemplate", {})
    return settings, template


def ensure_verification_email(idp, pool_id):
    """An update resets every setting that is not sent, so the current settings are sent back too."""
    with open(os.path.join(ROOT, "emails", "verification.html"), encoding="utf-8") as file:
        wanted = {"EmailSubject": VERIFICATION_SUBJECT, "EmailMessage": file.read().strip(),
                  "DefaultEmailOption": "CONFIRM_WITH_CODE"}
    before, template = pool_settings(idp, pool_id)
    if all(template.get(key) == value for key, value in wanted.items()):
        return say("Verification email: exists")
    try:
        idp.update_user_pool(
            UserPoolId=pool_id, VerificationMessageTemplate={**template, **wanted}, **before)
    except ClientError as err:  # only the look of the email, so the deployment goes on
        return say(f"Verification email: NOT updated. {err}")
    after, _ = pool_settings(idp, pool_id)
    changed = [name for name in {**before, **after} if before.get(name) != after.get(name)]
    say("Verification email: updated" + (f". CHECK these pool settings: {changed}" if changed else ""))


def ensure_layer():
    """Build the PDF layer once; the package list is kept in its description."""
    description = " ".join(LAYER_PACKAGES)
    versions = lam.list_layer_versions(LayerName=LAYER).get("LayerVersions", [])
    for version in versions:
        if version.get("Description") == description:
            say("PDF layer: exists")
            return version["LayerVersionArn"]
    say("PDF layer: building (about a minute)")
    with tempfile.TemporaryDirectory() as build:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check",
             "--platform", "manylinux2014_x86_64", "--implementation", "cp",
             "--python-version", "3.12", "--only-binary=:all:",
             "--target", os.path.join(build, "python"), *LAYER_PACKAGES], check=True)
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
            for folder, dirs, files in os.walk(build):
                dirs[:] = [d for d in dirs if d != "__pycache__"]
                for name in files:
                    full = os.path.join(folder, name)
                    archive.write(full, os.path.relpath(full, build))
    return lam.publish_layer_version(
        LayerName=LAYER, Description=description, Content={"ZipFile": data.getvalue()},
        CompatibleRuntimes=[RUNTIME])["LayerVersionArn"]


def package(source_file):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(os.path.join(ROOT, "backend", source_file), "lambda_function.py")
        if source_file == "generate_deleted_orders_report.py":
            fonts = os.path.join(ROOT, "backend", "fonts")
            for name in sorted(os.listdir(fonts)):
                archive.write(os.path.join(fonts, name), f"fonts/{name}")
    return data.getvalue()


def ensure_functions(role, env_by_function, layer_arn):
    arns = {}
    for name, (source_file, timeout) in FUNCTIONS.items():
        settings = {
            "Role": role, "Runtime": RUNTIME, "Handler": "lambda_function.lambda_handler",
            "Timeout": timeout, "MemorySize": 256,
            "Environment": {"Variables": env_by_function.get(name, {})},
            "Layers": [layer_arn] if name == "GenerateDeletedOrdersReport" else [],
        }
        code = package(source_file)
        try:
            lam.get_function(FunctionName=name)
            lam.update_function_code(FunctionName=name, ZipFile=code)
            lam.get_waiter("function_updated_v2").wait(FunctionName=name)
            result = lam.update_function_configuration(FunctionName=name, **settings)
            lam.get_waiter("function_updated_v2").wait(FunctionName=name)
            say(f"Lambda {name}: updated")
        except lam.exceptions.ResourceNotFoundException:
            result = lam.create_function(FunctionName=name, Code={"ZipFile": code}, **settings)
            lam.get_waiter("function_active_v2").wait(FunctionName=name)
            say(f"Lambda {name}: created")
        arns[name] = result["FunctionArn"]
    return arns


def ensure_queue():
    """Queue of imported orders. A message that fails 3 times moves to the dead-letter queue."""
    sqs = session.client("sqs")
    dlq_url = sqs.create_queue(QueueName=IMPORT_DLQ)["QueueUrl"]  # returns the existing one
    dlq_arn = sqs.get_queue_attributes(
        QueueUrl=dlq_url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    url = sqs.create_queue(QueueName=IMPORT_QUEUE)["QueueUrl"]
    sqs.set_queue_attributes(QueueUrl=url, Attributes={
        "VisibilityTimeout": "60",
        "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": 3})})
    say(f"Queue {IMPORT_QUEUE}: ready")
    return url, sqs.get_queue_attributes(
        QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]


def ensure_triggers(stream_arn, queue_arn):
    """Create the triggers, or switch them back on if they are off."""
    on_delete = {
        "EventSourceArn": stream_arn, "StartingPosition": "LATEST",
        "FilterCriteria": {"Filters": [{"Pattern": json.dumps({"eventName": ["REMOVE"]})}]}}
    triggers = {
        "SendDeleteNotification": on_delete,
        "BackupDeletedOrder": on_delete,
        "ProcessImportedOrder": {
            "EventSourceArn": queue_arn, "FunctionResponseTypes": ["ReportBatchItemFailures"]},
    }
    waiting = {}
    for name, settings in triggers.items():
        mappings = lam.list_event_source_mappings(FunctionName=name)["EventSourceMappings"]
        mapping = next((m for m in mappings if m["EventSourceArn"] == settings["EventSourceArn"]), None)
        if not mapping:
            mapping = lam.create_event_source_mapping(FunctionName=name, BatchSize=10, **settings)
            say(f"Trigger of {name}: created")
        elif mapping["State"] in ("Disabled", "Disabling"):
            wait_for_trigger(mapping["UUID"], "Disabled")
            lam.update_event_source_mapping(UUID=mapping["UUID"], Enabled=True)
            say(f"Trigger of {name}: was off, switched on")
        waiting[name] = mapping["UUID"]
    for name, uuid in waiting.items():
        say(f"Trigger of {name}: {wait_for_trigger(uuid, 'Enabled')}")


def wait_for_trigger(uuid, wanted):
    for _ in range(40):
        state = lam.get_event_source_mapping(UUID=uuid)["State"]
        if state == wanted:
            break
        time.sleep(3)
    return state


def ensure_api(api, account, pool_arn, function_arns):
    if not api:
        api = apigw.create_rest_api(name=API, endpointConfiguration={"types": ["REGIONAL"]})
        say("API: created")
    api_id = api["id"]
    authorizers = apigw.get_authorizers(restApiId=api_id)["items"]
    auth_id = next((a["id"] for a in authorizers if a["name"] == AUTHORIZER), None)
    if not auth_id:
        auth_id = apigw.create_authorizer(
            restApiId=api_id, name=AUTHORIZER, type="COGNITO_USER_POOLS", providerARNs=[pool_arn],
            identitySource="method.request.header.Authorization")["id"]

    resources = {r["path"]: r for r in apigw.get_resources(
        restApiId=api_id, limit=500, embed=["methods"])["items"]}
    for method, path, function in ROUTES:
        parent = "/"
        for part in path.strip("/").split("/"):
            current = parent.rstrip("/") + "/" + part
            if current not in resources:
                resources[current] = apigw.create_resource(
                    restApiId=api_id, parentId=resources[parent]["id"], pathPart=part)
            parent = current
        resource = resources[path]
        methods = resource.setdefault("resourceMethods", {})
        if method not in methods:
            add_method(api_id, resource["id"], method, auth_id, function_arns[function], account, path)
            methods[method] = {}
            say(f"Route {method} {path}: created")
        if "OPTIONS" not in methods:
            allowed = sorted({m for m, p, _ in ROUTES if p == path} | {"OPTIONS"})
            add_cors(api_id, resource["id"], ",".join(allowed))
            methods["OPTIONS"] = {}
    for kind in ("DEFAULT_4XX", "DEFAULT_5XX"):  # lets the browser read error answers too
        apigw.put_gateway_response(restApiId=api_id, responseType=kind, responseParameters={
            "gatewayresponse.header.Access-Control-Allow-Origin": "'*'",
            "gatewayresponse.header.Access-Control-Allow-Headers": CORS_ALLOW_HEADERS})
    apigw.create_deployment(restApiId=api_id, stageName=STAGE)
    return f"https://{api_id}.execute-api.{REGION}.amazonaws.com/{STAGE}"


def add_method(api_id, resource_id, method, auth_id, function_arn, account, path):
    ids = {"restApiId": api_id, "resourceId": resource_id, "httpMethod": method}
    apigw.put_method(**ids, authorizationType="COGNITO_USER_POOLS", authorizerId=auth_id)
    apigw.put_integration(
        **ids, type="AWS_PROXY", integrationHttpMethod="POST",
        uri=f"arn:aws:apigateway:{REGION}:lambda:path/2015-03-31/functions/{function_arn}/invocations")
    source = f"arn:aws:execute-api:{REGION}:{account}:{api_id}/*/{method}" + path.replace("{order_id}", "*")
    try:
        lam.add_permission(
            FunctionName=function_arn, Action="lambda:InvokeFunction",
            Principal="apigateway.amazonaws.com", SourceArn=source,
            StatementId="api-" + hashlib.sha256(source.encode()).hexdigest()[:16])
    except lam.exceptions.ResourceConflictException:
        pass  # the permission is already there


def add_cors(api_id, resource_id, allowed):
    ids = {"restApiId": api_id, "resourceId": resource_id, "httpMethod": "OPTIONS"}
    header = "method.response.header.Access-Control-Allow-"
    apigw.put_method(**ids, authorizationType="NONE")
    apigw.put_method_response(**ids, statusCode="200", responseParameters={
        header + name: False for name in ("Origin", "Headers", "Methods")})
    apigw.put_integration(**ids, type="MOCK",
                          requestTemplates={"application/json": '{"statusCode": 200}'})
    apigw.put_integration_response(**ids, statusCode="200", responseParameters={
        header + "Origin": "'*'", header + "Headers": CORS_ALLOW_HEADERS,
        header + "Methods": f"'{allowed}'"})


def main():
    account = session.client("sts").get_caller_identity()["Account"]
    print("Account:", account)
    if "--triggers" in sys.argv:  # quick fix for a new lab session
        table = session.client("dynamodb").describe_table(TableName=TABLE)["Table"]
        return ensure_triggers(table["LatestStreamArn"], ensure_queue()[1])
    if "--yes" not in sys.argv and input("Deploy to this account? Type yes: ").strip().lower() != "yes":
        return print("Stopped. Nothing was changed.")
    role = session.client("iam").get_role(RoleName="LabRole")["Role"]["Arn"]
    stream_arn = ensure_table()
    bucket = ensure_bucket(account)
    topic_arn = session.client("sns").create_topic(Name=TOPIC)["TopicArn"]  # returns the existing one
    queue_url, queue_arn = ensure_queue()
    api = find_api()
    pool_arn, client_id = ensure_user_pool(api)
    function_arns = ensure_functions(role, {
        "NotificationsHandler": {"SNS_TOPIC_ARN": topic_arn},
        "SendDeleteNotification": {"SNS_TOPIC_ARN": topic_arn},
        "BackupDeletedOrder": {"BUCKET_NAME": bucket},
        "GenerateDeletedOrdersReport": {"BUCKET_NAME": bucket},
        "ImportOrders": {"IMPORT_QUEUE_URL": queue_url},
    }, ensure_layer())
    ensure_triggers(stream_arn, queue_arn)
    url = ensure_api(api, account, pool_arn, function_arns)
    print("\nDONE. Settings for the web app:")
    print(json.dumps({"apiUrl": url, "region": REGION, "clientId": client_id}, indent=2))


if __name__ == "__main__":
    main()
