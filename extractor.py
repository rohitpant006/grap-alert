"""
GRAP Alert - Extractor Lambda
Triggered when a PDF lands in S3 (orders/... or schedule/...).
  1. Textract reads the text out of the PDF (works for scanned PDFs too).
  2. Bedrock (Amazon Nova) turns the legal text into structured rules (JSON).
  3. Each rule's "source_quote" is checked against the real PDF text.
     Rules whose quote can't be found are saved as unverified and never alerted.
  4. Rules go into DynamoDB, then the Matcher Lambda is started.

Environment variables:
  RULES_TABLE       DynamoDB table name for rules
  MODEL_ID          Bedrock model or inference profile ID (e.g. an Amazon Nova Lite ID)
  MATCHER_FUNCTION  name of the Matcher Lambda
"""
import json
import os
import re
import time
from urllib.parse import unquote_plus

import boto3

s3 = boto3.client("s3")
textract = boto3.client("textract")
bedrock = boto3.client("bedrock-runtime")
lambda_client = boto3.client("lambda")
rules_table = boto3.resource("dynamodb").Table(os.environ["RULES_TABLE"])

MODEL_ID = os.environ["MODEL_ID"]
MATCHER_FUNCTION = os.environ["MATCHER_FUNCTION"]

PROMPT = """You read official GRAP documents from India's Commission for Air Quality Management (CAQM).
Extract every restriction that affects ordinary residents of Delhi-NCR.

Reply with ONLY a JSON object, no other text, in exactly this shape:
{
  "order_title": "short title of the document",
  "order_date": "YYYY-MM-DD or empty",
  "action": "invoke" or "revoke" or "other",
  "stage": "I" or "II" or "III" or "IV" or "",
  "effective_from": "when the measures start, as written in the document",
  "rules": [
    {
      "category": "vehicle" or "school" or "construction" or "dg_set",
      "stage": "the GRAP stage this measure belongs to: I, II, III or IV",
      "applies_to": {
        "fuel": ["petrol", "diesel", "cng", "electric"],
        "norms": ["BS-III", "BS-IV", "BS-VI"],
        "vehicle_types": ["car", "two_wheeler", "commercial"],
        "registration": ["delhi", "ncr", "outside_ncr"],
        "classes_from": 1,
        "classes_to": 12
      },
      "action": "banned" or "restricted" or "online" or "hybrid" or "allowed",
      "summary": "one plain-English sentence a resident understands",
      "source_quote": "the exact sentence from the document this rule comes from, copied word for word"
    }
  ]
}

How to fill it in:
- In applies_to, only include the fields that matter for that category. Use an empty list [] when a rule covers every value.
- Vehicle fields are only for "vehicle". classes_from/classes_to are only for "school" (Class 1 = 1, Class 12 = 12, nursery/pre-primary = 0).
- "registration": "ncr" means NCR districts outside Delhi; "outside_ncr" means registered outside NCR.
- If the order lifts (revokes) a stage, set action "revoke" and list the lifted measures with rule action "allowed".
- Never invent a rule. If something is unclear, leave it out.
- source_quote must be copied exactly from the text, never paraphrased.

Document text:
"""


def read_pdf_text(bucket, key):
    """Ask Textract to read every page of the PDF, wait for it, and return all lines as one string."""
    job = textract.start_document_text_detection(
        DocumentLocation={"S3Object": {"Bucket": bucket, "Name": key}}
    )
    job_id = job["JobId"]

    # Textract works in the background: check every 3 seconds until it's done
    while True:
        time.sleep(3)
        result = textract.get_document_text_detection(JobId=job_id)
        if result["JobStatus"] != "IN_PROGRESS":
            break
    if result["JobStatus"] != "SUCCEEDED":
        raise RuntimeError(f"Textract failed: {result.get('StatusMessage')}")

    # Results come in pages ("NextToken"); collect every LINE block from all of them
    lines = []
    while True:
        lines += [block["Text"] for block in result["Blocks"] if block["BlockType"] == "LINE"]
        token = result.get("NextToken")
        if not token:
            break
        result = textract.get_document_text_detection(JobId=job_id, NextToken=token)
    return "\n".join(lines)


def ask_bedrock(document_text):
    """Send the prompt + document to the model and parse the JSON it returns."""
    response = bedrock.converse(
        modelId=MODEL_ID,
        messages=[{"role": "user", "content": [{"text": PROMPT + document_text[:60000]}]}],
        inferenceConfig={"maxTokens": 4000, "temperature": 0},  # temperature 0 = consistent answers
    )
    reply = response["output"]["message"]["content"][0]["text"]
    # Models sometimes wrap JSON in ```json fences; keep only the {...} part
    start, end = reply.find("{"), reply.rfind("}")
    return json.loads(reply[start:end + 1])


def simplify(text):
    """Lowercase and keep only letters/digits, so line breaks, quotes and dashes don't break matching."""
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def quote_is_real(quote, document_text):
    """The safety check: the model's quote must really appear in the PDF."""
    quote = simplify(quote or "")
    return len(quote) >= 15 and quote in simplify(document_text)


def lambda_handler(event, context):
    for record in event["Records"]:
        bucket = record["s3"]["bucket"]["name"]
        key = unquote_plus(record["s3"]["object"]["key"])  # S3 sends keys URL-encoded

        # The GRAP schedule (stage-by-stage list of measures) is stored under one fixed ID
        is_schedule = key.startswith("schedule/")
        order_id = "schedule" if is_schedule else key.split("/")[-1].removesuffix(".pdf")

        text = read_pdf_text(bucket, key)
        data = ask_bedrock(text)
        rules = data.get("rules") or []

        verified = 0
        with rules_table.batch_writer() as batch:
            # One "_meta" row describing the order itself
            batch.put_item(Item={
                "order_id": order_id,
                "rule_id": "_meta",
                "s3_key": key,
                "title": data.get("order_title") or "",
                "order_date": data.get("order_date") or "",
                "action": data.get("action") or "",
                "stage": data.get("stage") or "",
                "effective_from": data.get("effective_from") or "",
                "rule_count": len(rules),
            })
            # One row per rule; the full rule is stored as JSON text
            for i, rule in enumerate(rules):
                ok = quote_is_real(rule.get("source_quote"), text)
                verified += ok
                batch.put_item(Item={
                    "order_id": order_id,
                    "rule_id": f"r{i:02d}",
                    "category": rule.get("category") or "",
                    "verified": ok,
                    "rule_json": json.dumps(rule),
                })

        print(f"{key}: {len(rules)} rules extracted, {verified} verified")

        # Orders trigger alerts; the schedule is only reference data
        if not is_schedule:
            lambda_client.invoke(
                FunctionName=MATCHER_FUNCTION,
                InvocationType="Event",  # start it and don't wait
                Payload=json.dumps({"order_id": order_id}),
            )
    return {"ok": True}
