"""
GRAP Alert - Matcher Lambda
Started by the Extractor with {"order_id": "..."}.
Loads the order's verified rules (plus the stage-wise GRAP schedule when an
order invokes a stage), checks every user profile against them with plain
code (no AI), and sends each affected user ONE Telegram message.

Environment variables:
  RULES_TABLE     DynamoDB rules table
  USERS_TABLE     DynamoDB users table
  TELEGRAM_TOKEN  your bot token from @BotFather
"""
import json
import os
import urllib.request

import boto3
from boto3.dynamodb.conditions import Key

dynamodb = boto3.resource("dynamodb")
rules_table = dynamodb.Table(os.environ["RULES_TABLE"])
users_table = dynamodb.Table(os.environ["USERS_TABLE"])
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]

STAGES = {"I": 1, "II": 2, "III": 3, "IV": 4}
NORM_ALIASES = {"bs3": "bsiii", "bs4": "bsiv", "bs6": "bsvi"}


def stage_number(value):
    """'Stage-III', 'III' or 'iii' -> 3. Returns None if it isn't a stage."""
    text = str(value or "").upper().replace("STAGE", "").replace("-", "").strip()
    return STAGES.get(text)


def clean(value):
    """'BS-IV' -> 'bsiv', 'BS4' -> 'bsiv', 'Two Wheeler' -> 'twowheeler'."""
    text = "".join(ch for ch in str(value or "").lower() if ch.isalnum())
    return NORM_ALIASES.get(text, text)


def list_allows(allowed, user_value):
    """An empty list means 'everyone'. Otherwise the user's value must be in the list."""
    if not allowed:
        return True
    return clean(user_value) in {clean(v) for v in allowed}


def rule_applies(rule, user):
    """Decide, with ordinary code, whether one rule affects one user."""
    who = rule.get("applies_to") or {}
    category = rule.get("category")

    if category == "vehicle":
        if not user.get("vehicle_type"):  # user has no vehicle
            return False
        return (list_allows(who.get("fuel"), user.get("vehicle_fuel"))
                and list_allows(who.get("norms"), user.get("vehicle_norm"))
                and list_allows(who.get("vehicle_types"), user.get("vehicle_type"))
                and list_allows(who.get("registration"), user.get("vehicle_registration")))

    if category == "school":
        if user.get("child_class") in (None, ""):
            return False
        low = who.get("classes_from")
        high = who.get("classes_to")
        low = 0 if low in (None, "") else int(low)
        high = 12 if high in (None, "") else int(high)
        return low <= int(user["child_class"]) <= high

    if category == "construction":
        return bool(user.get("has_construction"))

    if category == "dg_set":
        return bool(user.get("uses_dg_set"))

    return False


def load_rules(order_id):
    """Return (meta row, list of VERIFIED rules) for one order."""
    items = rules_table.query(KeyConditionExpression=Key("order_id").eq(order_id))["Items"]
    meta = next((item for item in items if item["rule_id"] == "_meta"), {})
    rules = [json.loads(item["rule_json"]) for item in items
             if item["rule_id"] != "_meta" and item.get("verified")]
    return meta, rules


def dedupe(rules):
    """Drop repeats (the order and the schedule often list the same measure)."""
    seen, unique = set(), []
    for rule in rules:
        key = (rule.get("category"), rule.get("action"),
               json.dumps(rule.get("applies_to") or {}, sort_keys=True))
        if key not in seen:
            seen.add(key)
            unique.append(rule)
    return unique


def build_message(meta, rules):
    stage = meta.get("stage")
    if meta.get("action") == "revoke":
        header = f"Good news: GRAP Stage {stage} restrictions have been lifted."
    elif stage:
        header = f"GRAP Stage {stage} is now in force in Delhi-NCR."
    else:
        header = "A new GRAP order has been issued."

    lines = [header]
    if meta.get("effective_from"):
        lines.append(f"From: {meta['effective_from']}")
    lines += ["", "What it means for you:"]
    for rule in rules:
        lines.append(f"- {rule.get('summary', '')}")
        quote = (rule.get("source_quote") or "")[:300]
        lines.append(f'  Order says: "{quote}"')
    lines += ["", f"Source: {meta.get('title') or 'CAQM order'}", "Send /stop to unsubscribe."]
    return "\n".join(lines)[:4000]  # Telegram's limit is 4096 characters


def send_telegram(chat_id, text):
    body = json.dumps({"chat_id": chat_id, "text": text}).encode()
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
        data=body, headers={"Content-Type": "application/json"},
    )
    urllib.request.urlopen(request, timeout=10)


def lambda_handler(event, context):
    meta, rules = load_rules(event["order_id"])

    # Orders usually just say "invoke Stage III". Stages are cumulative,
    # so add every schedule measure from Stage I up to that stage.
    level = stage_number(meta.get("stage"))
    if meta.get("action") == "invoke" and level:
        _, schedule_rules = load_rules("schedule")
        rules += [r for r in schedule_rules if (stage_number(r.get("stage")) or 99) <= level]
    rules = dedupe(rules)

    users = users_table.scan()["Items"]
    sent = 0
    for user in users:
        mine = [rule for rule in rules if rule_applies(rule, user)]
        if not mine:
            continue  # nothing affects this user: don't spam them
        try:
            send_telegram(user["chat_id"], build_message(meta, mine))
            sent += 1
        except Exception as error:  # e.g. user blocked the bot; keep going for everyone else
            print(f"Could not message {user['chat_id']}: {error}")

    print(f"order {event['order_id']}: {len(rules)} rules, {len(users)} users, {sent} alerts sent")
    return {"sent": sent}
