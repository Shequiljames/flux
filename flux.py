#!/usr/bin/env python3
"""
FLUX — AI Content Multiplier
Free: 5 uses/day  |  Pro: $9/month unlimited
"""

import json
import os
import secrets
import string
from datetime import date, datetime
from pathlib import Path

import anthropic
import stripe
from flask import Flask, request, jsonify, send_file, redirect
from flask_cors import CORS

# ── Config ────────────────────────────────────────────────────

app = Flask(__name__)
CORS(app)

client = anthropic.Anthropic()

stripe.api_key          = os.getenv("STRIPE_SECRET_KEY", "")
STRIPE_PUBLISHABLE_KEY  = os.getenv("STRIPE_PUBLISHABLE_KEY", "")
STRIPE_PRICE_ID         = os.getenv("STRIPE_PRICE_ID", "")          # price_xxx from dashboard
STRIPE_WEBHOOK_SECRET   = os.getenv("STRIPE_WEBHOOK_SECRET", "")

FREE_DAILY_LIMIT = 5
FLUX_DIR         = Path(__file__).parent
USAGE_FILE       = FLUX_DIR / "usage.json"
TOKENS_FILE      = FLUX_DIR / "paid_tokens.json"

# ── Storage helpers ───────────────────────────────────────────

def load_json(path, default):
    if path.exists():
        with open(path) as f:
            return json.load(f)
    return default

def save_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2)

def get_usage():    return load_json(USAGE_FILE, {})
def get_tokens():   return load_json(TOKENS_FILE, {})

# ── Usage tracking ────────────────────────────────────────────

def get_ip():
    return request.headers.get("X-Forwarded-For", request.remote_addr)

def check_and_increment(ip, token=None):
    """
    Returns (allowed: bool, remaining: int, is_pro: bool)
    """
    # Pro token check
    if token:
        tokens = get_tokens()
        if token in tokens and tokens[token].get("active"):
            return True, 999, True

    # Free tier
    today  = str(date.today())
    usage  = get_usage()
    record = usage.get(ip, {})

    if record.get("date") != today:
        record = {"date": today, "count": 0}

    count = record["count"]
    if count >= FREE_DAILY_LIMIT:
        return False, 0, False

    record["count"] = count + 1
    usage[ip] = record
    save_json(USAGE_FILE, usage)
    remaining = FREE_DAILY_LIMIT - record["count"]
    return True, remaining, False

def get_remaining(ip, token=None):
    if token:
        tokens = get_tokens()
        if token in tokens and tokens[token].get("active"):
            return 999, True
    today  = str(date.today())
    usage  = get_usage()
    record = usage.get(ip, {})
    if record.get("date") != today:
        return FREE_DAILY_LIMIT, False
    used = record.get("count", 0)
    return max(0, FREE_DAILY_LIMIT - used), False

# ── Token generation ──────────────────────────────────────────

def make_token():
    alphabet = string.ascii_letters + string.digits
    return "flx_" + "".join(secrets.choice(alphabet) for _ in range(32))

# ── Prompts ───────────────────────────────────────────────────

PROMPTS = {
    "twitter": """You are a viral Twitter/X thread writer. Convert the content below into a compelling thread.

Rules:
- Tweet 1 is a STRONG hook — make people stop scrolling
- Number each tweet: 1/, 2/, etc.
- Each tweet is max 280 characters
- Conversational, punchy, no fluff
- End with a memorable closer tweet (label it with 🧵)
- 8–12 tweets total
- Max 2 relevant hashtags, only at the very end
- No cringe phrases like "buckle up" or "thread time"

Content:
{content}

Write the thread now:""",

    "linkedin": """You are a top LinkedIn creator. Convert the content below into a high-performing post.

Rules:
- First line is a hook — no emoji, no greeting, just a bold statement or question
- Short paragraphs (2-3 lines max)
- Add a personal insight or "lesson learned" angle
- End with one thought-provoking question to drive comments
- 150–250 words
- 3–5 emojis, placed naturally (not at the start of every line)
- Professional but human — write like a real person, not a corporate press release

Content:
{content}

Write the LinkedIn post now:""",

    "email": """You are an email newsletter writer. Convert the content below into a newsletter section.

Rules:
- First line: write a compelling subject line prefixed with "Subject: "
- Then blank line, then the email body
- Open with immediate value — no "hope this finds you well"
- Short paragraphs and occasional bullet points
- Personal, conversational tone — like writing to a smart friend
- End with one clear takeaway or action item
- 200–300 words for the body

Content:
{content}

Write the email now:""",

    "tldr": """Summarize the content below into exactly 3 bullet points. Each bullet is one punchy sentence — a key insight or takeaway. Start each with "→ ".

Content:
{content}

Write the 3-bullet summary now:""",
}

# ── Routes ────────────────────────────────────────────────────

@app.route("/")
def ui():
    return send_file(str(FLUX_DIR / "flux_ui.html"))


@app.route("/health")
def health():
    ip    = get_ip()
    token = request.headers.get("X-Flux-Token") or request.args.get("token")
    remaining, is_pro = get_remaining(ip, token)
    return jsonify({
        "status":    "running",
        "is_pro":    is_pro,
        "remaining": remaining,
        "limit":     FREE_DAILY_LIMIT,
        "stripe_pk": STRIPE_PUBLISHABLE_KEY,
    })


@app.route("/repurpose", methods=["POST"])
def repurpose():
    ip    = get_ip()
    token = request.headers.get("X-Flux-Token")
    data  = request.get_json()

    content = (data.get("content") or "").strip()
    formats = data.get("formats") or ["twitter", "linkedin", "email", "tldr"]

    if not content:
        return jsonify({"error": "No content provided"}), 400
    if len(content) < 50:
        return jsonify({"error": "Content is too short — paste at least a paragraph"}), 400

    allowed, remaining, is_pro = check_and_increment(ip, token)
    if not allowed:
        return jsonify({
            "error":       "limit_reached",
            "message":     "You've used all 5 free generations today.",
            "upgrade_url": "/subscribe",
        }), 429

    results = {}
    truncated = content[:4000]

    for fmt in formats:
        if fmt not in PROMPTS:
            continue
        try:
            response = client.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=1500,
                messages=[{"role": "user",
                           "content": PROMPTS[fmt].format(content=truncated)}]
            )
            results[fmt] = response.content[0].text.strip()
        except Exception as e:
            results[fmt] = f"Error: {str(e)}"

    return jsonify({"results": results, "remaining": remaining, "is_pro": is_pro})


# ── Stripe ────────────────────────────────────────────────────

@app.route("/subscribe")
def subscribe():
    if not stripe.api_key or not STRIPE_PRICE_ID:
        return "Stripe not configured. Add STRIPE_SECRET_KEY and STRIPE_PRICE_ID to your environment.", 500

    session = stripe.checkout.Session.create(
        mode="subscription",
        payment_method_types=["card"],
        line_items=[{"price": STRIPE_PRICE_ID, "quantity": 1}],
        success_url=request.host_url + "success?session_id={CHECKOUT_SESSION_ID}",
        cancel_url=request.host_url,
    )
    return redirect(session.url, code=303)


@app.route("/success")
def success():
    session_id = request.args.get("session_id")
    if not session_id:
        return redirect("/")

    try:
        session  = stripe.checkout.Session.retrieve(session_id)
        email    = session.get("customer_details", {}).get("email", "unknown")
        token    = make_token()
        tokens   = get_tokens()
        tokens[token] = {
            "email":      email,
            "created_at": datetime.now().isoformat(),
            "active":     True,
            "session_id": session_id,
        }
        save_json(TOKENS_FILE, tokens)
        return send_file(str(FLUX_DIR / "success.html")), 200, {"X-Flux-Token": token, "X-Flux-Email": email}
    except Exception as e:
        return f"Error activating Pro: {str(e)}", 500


@app.route("/webhook", methods=["POST"])
def webhook():
    payload = request.get_data()
    sig     = request.headers.get("Stripe-Signature", "")

    try:
        event = stripe.Webhook.construct_event(payload, sig, STRIPE_WEBHOOK_SECRET)
    except Exception:
        return jsonify({"error": "Invalid signature"}), 400

    if event["type"] == "customer.subscription.deleted":
        # Deactivate tokens for this customer
        customer_id = event["data"]["object"]["customer"]
        tokens = get_tokens()
        for tok, info in tokens.items():
            if info.get("customer_id") == customer_id:
                info["active"] = False
        save_json(TOKENS_FILE, tokens)

    return jsonify({"received": True})


if __name__ == "__main__":
    port = int(os.getenv("PORT", 7000))
    host = "0.0.0.0" if os.getenv("RAILWAY_ENVIRONMENT") else "127.0.0.1"
    print(f"\n⚡ FLUX running at http://{host}:{port}")
    print(f"   Free limit : {FREE_DAILY_LIMIT} uses/day")
    print(f"   Stripe     : {'configured' if stripe.api_key else 'NOT configured'}")
    print(f"   Env        : {os.getenv('RAILWAY_ENVIRONMENT', 'local')}\n")
    app.run(host=host, port=port, debug=False)
