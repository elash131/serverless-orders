import json
import os
from datetime import datetime, timezone

import boto3
from fpdf import FPDF

s3 = boto3.client("s3")
BUCKET_NAME = os.environ["BUCKET_NAME"]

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


def safe_text(value):
    """Ensure text renders cleanly with built-in Helvetica (Latin-1) without crashing."""
    text = str(value if value is not None else "N/A")
    return text.encode("latin-1", "replace").decode("latin-1")


def parse_backup_txt(content):
    """Parse key: value lines written by BackupDeletedOrder."""
    record = {}
    for line in content.splitlines():
        if ":" in line:
            key, val = line.split(":", 1)
            record[key.strip()] = val.strip()
    return record


def fetch_deleted_orders(business_id):
    """Read ONLY backup .txt files belonging to this business_id."""
    prefix = f"backups/{business_id}/"
    orders = []
    paginator = s3.get_paginator("list_objects_v2")

    for page in paginator.paginate(Bucket=BUCKET_NAME, Prefix=prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if not key.endswith(".txt"):
                continue
            resp = s3.get_object(Bucket=BUCKET_NAME, Key=key)
            content = resp["Body"].read().decode("utf-8", errors="replace")
            parsed = parse_backup_txt(content)
            # Double-check tenant isolation
            if parsed.get("business_id") == business_id:
                orders.append(parsed)

    # Sort newest deleted first
    orders.sort(key=lambda o: o.get("deleted_at", ""), reverse=True)
    return orders


def build_pdf_bytes(business_id, business_email, deleted_orders, generated_at):
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    # Header
    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(0, 10, "Deleted Orders Report", ln=True, align="C")
    pdf.ln(3)

    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 6, safe_text(f"Business Email: {business_email}"), ln=True)
    pdf.cell(0, 6, safe_text(f"Business ID: {business_id}"), ln=True)
    pdf.cell(0, 6, safe_text(f"Generated At (UTC): {generated_at}"), ln=True)
    pdf.cell(0, 6, safe_text(f"Total Deleted Orders: {len(deleted_orders)}"), ln=True)
    pdf.ln(6)

    if not deleted_orders:
        pdf.set_font("Helvetica", "I", 12)
        pdf.cell(0, 10, "No deleted orders were found for this business.", ln=True)
    else:
        for idx, order in enumerate(deleted_orders, start=1):
            pdf.set_font("Helvetica", "B", 11)
            pdf.cell(
                0,
                8,
                safe_text(f"#{idx}  Order ID: {order.get('order_id', 'N/A')}"),
                ln=True,
            )
            pdf.set_font("Helvetica", "", 10)
            pdf.multi_cell(
                0,
                6,
                safe_text(
                    f"  Customer Name:       {order.get('customer_name', 'N/A')}\n"
                    f"  Product Description: {order.get('product_description', 'N/A')}\n"
                    f"  Price:               {order.get('price', 'N/A')}\n"
                    f"  Created At:          {order.get('creation_date', 'N/A')}\n"
                    f"  Last Modified:       {order.get('last_modified_date', 'N/A')}\n"
                    f"  Deleted At:          {order.get('deleted_at', 'N/A')}"
                ),
            )
            pdf.ln(3)

    raw_output = pdf.output(dest="S")
    return bytes(raw_output) if isinstance(raw_output, (bytes, bytearray)) else raw_output.encode("latin-1")


def lambda_handler(event, context):
    if event.get("httpMethod") == "OPTIONS":
        return build_response(200, {})

    business_id, business_email = get_authenticated_user(event)
    if not business_id or not business_email:
        return build_response(401, {"error": "Unauthorized: Missing verified user identity"})

    try:
        deleted_orders = fetch_deleted_orders(business_id)
        now = datetime.now(timezone.utc)
        generated_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        file_ts = now.strftime("%Y%m%d-%H%M%S")

        pdf_bytes = build_pdf_bytes(business_id, business_email, deleted_orders, generated_at)
        report_key = f"reports/{business_id}/deleted-orders-{file_ts}.pdf"

        s3.put_object(
            Bucket=BUCKET_NAME,
            Key=report_key,
            Body=pdf_bytes,
            ContentType="application/pdf",
        )

        # Generate a secure pre-signed URL valid for 15 minutes (900 seconds)
        download_url = s3.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": BUCKET_NAME,
                "Key": report_key,
            },
            ExpiresIn=900,
        )

        message = (
            f"PDF report generated with {len(deleted_orders)} deleted order(s)."
            if deleted_orders
            else "No deleted orders found. A summary PDF report was generated."
        )

        return build_response(
            200,
            {
                "message": message,
                "deleted_orders_count": len(deleted_orders),
                "report_key": report_key,
                "download_url": download_url,
                "expires_in_seconds": 900,
            },
        )
    except Exception as e:
        print(f"Error generating PDF report: {e}")
        return build_response(500, {"error": "Failed to generate PDF report"})
