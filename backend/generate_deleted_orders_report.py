import json
import os
import re
from datetime import datetime, timezone

import boto3
from fpdf import FPDF

s3 = boto3.client("s3")
BUCKET_NAME = os.environ["BUCKET_NAME"]
FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
LINK_SECONDS = 900
# Colors of the web app
PETROL, YELLOW, INK, WHITE = (11, 60, 73), (245, 181, 27), (20, 38, 44), (255, 255, 255)

CORS_HEADERS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type,Authorization",
    "Access-Control-Allow-Methods": "POST,OPTIONS",
}

# Backup field -> label in the report
FIELDS = [
    ("customer_name", "Customer name"),
    ("product_description", "Product"),
    ("price", "Price"),
    ("creation_date", "Created"),
    ("last_modified_date", "Last modified"),
    ("deleted_at", "Deleted"),
]
DATE_FIELDS = {"creation_date", "last_modified_date", "deleted_at"}


def build_response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": CORS_HEADERS,
        "body": json.dumps(body, ensure_ascii=False),
    }


def get_authenticated_user(event):
    """Extract verified business_id (sub) and business_email from Cognito JWT claims."""
    claims = (
        event.get("requestContext", {})
        .get("authorizer", {})
        .get("claims", {})
    )
    return claims.get("sub"), claims.get("email")


def unescape(value):
    """Undo one_line() of BackupDeletedOrder."""
    return re.sub(r"\\(n|\\)", lambda m: "\n" if m.group(1) == "n" else "\\", value)


def parse_backup_txt(content):
    """Parse key: value lines written by BackupDeletedOrder."""
    record = {}
    for line in content.splitlines():
        key, separator, value = line.partition(":")
        if separator:
            record[key.strip()] = unescape(value.strip())
    return record


def fetch_deleted_orders(business_id):
    """Read ONLY backup .txt files belonging to this business_id."""
    orders = []
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=BUCKET_NAME, Prefix=f"backups/{business_id}/"):
        for obj in page.get("Contents", []):
            if not obj["Key"].endswith(".txt"):
                continue
            resp = s3.get_object(Bucket=BUCKET_NAME, Key=obj["Key"])
            parsed = parse_backup_txt(resp["Body"].read().decode("utf-8", errors="replace"))
            # Double-check tenant isolation
            if parsed.get("business_id") == business_id:
                orders.append(parsed)
    orders.sort(key=lambda o: o.get("deleted_at", ""), reverse=True)
    return orders


def format_date(value):
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").strftime("%d/%m/%Y %H:%M UTC")
    except (TypeError, ValueError):
        return value or "-"


def build_pdf_bytes(business_email, deleted_orders, generated_at):
    pdf = FPDF()
    # Hebrew needs a Unicode font and text shaping, which puts right-to-left text in order
    pdf.add_font("DejaVu", "", os.path.join(FONT_DIR, "DejaVuSans.ttf"))
    pdf.add_font("DejaVu", "B", os.path.join(FONT_DIR, "DejaVuSans-Bold.ttf"))
    pdf.set_font("DejaVu", "", 10)
    pdf.set_text_shaping(True)
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    label_width = 35
    value_width = pdf.epw - label_width

    def row(label, value, bold=False, fill=False):
        pdf.set_text_color(WHITE if fill else INK)
        pdf.set_font("DejaVu", "B", 10)
        pdf.cell(label_width, 7, label, fill=fill)
        pdf.set_font("DejaVu", "B" if bold else "", 10)
        pdf.multi_cell(value_width, 7, value, align="L", fill=fill, new_x="LMARGIN", new_y="NEXT")

    pdf.set_fill_color(PETROL)
    pdf.rect(0, 0, pdf.w, 36, style="F")
    pdf.set_fill_color(YELLOW)
    pdf.rect(0, 36, pdf.w, 2.5, style="F")
    pdf.set_text_color(WHITE)
    pdf.set_font("DejaVu", "B", 10)
    pdf.cell(0, 5, "Order Management", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("DejaVu", "B", 24)
    pdf.cell(0, 15, "Deleted orders report", new_x="LMARGIN", new_y="NEXT")
    pdf.set_y(46)
    row("Business", business_email)
    row("Generated", format_date(generated_at))
    row("Orders", str(len(deleted_orders)))
    pdf.ln(4)

    if not deleted_orders:
        pdf.set_text_color(INK)
        pdf.set_font("DejaVu", "", 12)
        pdf.cell(0, 10, "No deleted orders were found.", new_x="LMARGIN", new_y="NEXT")

    pdf.set_fill_color(PETROL)
    for order in deleted_orders:
        if pdf.will_page_break(50):
            pdf.add_page()
        row("Order ID", order.get("order_id", "-"), bold=True, fill=True)
        for field, label in FIELDS:
            value = order.get(field) or "-"
            if field == "price":
                value += f" {order.get('currency', 'ILS')}"  # older backups have no currency
            row(label, format_date(value) if field in DATE_FIELDS else value)
        pdf.ln(4)

    return bytes(pdf.output())


def lambda_handler(event, context):
    if event.get("httpMethod") == "OPTIONS":
        return build_response(200, {})

    business_id, business_email = get_authenticated_user(event)
    if not business_id or not business_email:
        return build_response(401, {"error": "Unauthorized: Missing verified user identity"})

    try:
        deleted_orders = fetch_deleted_orders(business_id)
        now = datetime.now(timezone.utc)
        pdf_bytes = build_pdf_bytes(business_email, deleted_orders, now.strftime("%Y-%m-%dT%H:%M:%SZ"))
        file_name = f"deleted-orders-{now.strftime('%Y%m%d-%H%M%S')}.pdf"
        report_key = f"reports/{business_id}/{file_name}"
        s3.put_object(
            Bucket=BUCKET_NAME, Key=report_key, Body=pdf_bytes, ContentType="application/pdf"
        )
        # Temporary link to this one file only
        download_url = s3.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": BUCKET_NAME,
                "Key": report_key,
                "ResponseContentDisposition": f'attachment; filename="{file_name}"',
            },
            ExpiresIn=LINK_SECONDS,
        )
        count = len(deleted_orders)
        return build_response(
            200,
            {
                "message": f"Report created. Deleted orders: {count}." if count else "No deleted orders were found. An empty report was created.",
                "deleted_orders_count": count,
                "download_url": download_url,
                "expires_in_seconds": LINK_SECONDS,
            },
        )
    except Exception as e:
        print(f"Error generating PDF report: {e}")
        return build_response(500, {"error": "Failed to generate PDF report"})
