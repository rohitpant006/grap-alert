"""
GRAP Alert - API Lambda (has a Function URL)
Two routes:
  POST /telegram  Telegram calls this when someone messages your bot.
                  /start -> sends them a personal sign-up link
                  /stop  -> deletes their profile
  POST /signup    The sign-up web page sends the user's profile here.

Environment variables:
  USERS_TABLE     DynamoDB users table
  TELEGRAM_TOKEN  bot token from @BotFather
  WEBHOOK_SECRET  any random string; Telegram sends it back so we know the call is real
  LINK_SECRET     another random string; used to sign each user's sign-up link
  SIGNUP_URL      the Amplify URL of the sign-up page
"""
import base64
import hashlib
import hmac
import json
import os
import urllib.request

import boto3

users_table = boto3.resource("dynamodb").Table(os.environ["USERS_TABLE"])
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"]
LINK_SECRET = os.environ["LINK_SECRET"]
SIGNUP_URL = os.environ["SIGNUP_URL"]

# Only these values are accepted from the form (must match matcher.py and the prompt)
ALLOWED = {
    "vehicle_type": {"", "car", "two_wheeler", "commercial"},
    "vehicle_fuel": {"", "petrol", "diesel", "cng", "electric"},
    "vehicle_norm": {"", "BS-III", "BS-IV", "BS-VI"},
    "vehicle_registration": {"", "delhi", "ncr", "outside_ncr"},
}


def sign(chat_id):
    """A signature only our server can make, so nobody can sign up someone else's Telegram chat."""
    return hmac.new(LINK_SECRET.encode(), str(chat_id).encode(), hashlib.sha256).hexdigest()[:20]


def respond(status, data):
    return {"statusCode": status, "headers": {"Content-Type": "application/json"}, "body": json.dumps(data)}


def send_telegram(chat_id, text):
    body = json.dumps({"chat_id": chat_id, "text": text}).encode()
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
        data=body, headers={"Content-Type": "application/json"},
    )
    urllib.request.urlopen(request, timeout=10)


def handle_telegram(headers, body):
    # Reject calls that don't carry our secret: they aren't from Telegram
    if not hmac.compare_digest(headers.get("x-telegram-bot-api-secret-token", ""), WEBHOOK_SECRET):
        return respond(403, {"error": "forbidden"})

    message = json.loads(body).get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    text = (message.get("text") or "").strip()
    if not chat_id:
        return respond(200, {"ok": True})  # not a normal text message; ignore

    try:
        if text.startswith("/start"):
            link = f"{SIGNUP_URL}?chat_id={chat_id}&sig={sign(chat_id)}"
            send_telegram(chat_id, "Welcome to GRAP Alert!\n\nTell us about your vehicle and family "
                                   "(takes 30 seconds), and we'll message you only when a smog order affects you:\n"
                                   + link)
        elif text.startswith("/stop"):
            users_table.delete_item(Key={"chat_id": str(chat_id)})
            send_telegram(chat_id, "You're unsubscribed. Send /start any time to join again.")
        else:
            send_telegram(chat_id, "Send /start to set up alerts, or /stop to unsubscribe.")
    except Exception as error:
        print(f"Telegram reply failed: {error}")
    # Always answer 200, otherwise Telegram keeps retrying the same message
    return respond(200, {"ok": True})


def handle_signup(body):
    try:
        data = json.loads(body)
    except ValueError:
        return respond(400, {"error": "Bad request"})

    chat_id = str(data.get("chat_id") or "")
    if not chat_id or not hmac.compare_digest(str(data.get("sig") or ""), sign(chat_id)):
        return respond(403, {"error": "This sign-up link isn't valid. Send /start to the bot again."})

    item = {"chat_id": chat_id}
    for field, allowed in ALLOWED.items():
        value = str(data.get(field) or "")
        if value not in allowed:
            return respond(400, {"error": f"Invalid value for {field}"})
        item[field] = value

    child = data.get("child_class")
    if child not in (None, ""):
        try:
            child = int(child)
        except (TypeError, ValueError):
            return respond(400, {"error": "Invalid class"})
        if not 0 <= child <= 12:
            return respond(400, {"error": "Class must be between 0 (nursery) and 12"})
        item["child_class"] = child

    item["has_construction"] = bool(data.get("has_construction"))
    item["uses_dg_set"] = bool(data.get("uses_dg_set"))

    users_table.put_item(Item=item)  # creates or replaces this user's profile
    try:
        send_telegram(chat_id, "You're all set! We'll message you here when a GRAP order affects you.")
    except Exception as error:
        print(f"Confirmation message failed: {error}")
    return respond(200, {"ok": True})


def lambda_handler(event, context):
    path = event.get("rawPath", "")
    method = event["requestContext"]["http"]["method"]
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode()

    if method == "POST" and path == "/telegram":
        return handle_telegram(headers, body)
    if method == "POST" and path == "/signup":
        return handle_signup(body)
    return respond(404, {"error": "Not found"})
