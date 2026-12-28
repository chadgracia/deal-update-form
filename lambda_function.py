"""
deal_update_form.py
───────────────────
Lambda URL handler for the deal update form.

Routes:
  GET  ?deal_id=X&token=Y             → show pre-populated update form
  POST (form submit)                   → update Pipeline directly, email Chad, show success page
  GET  ?action=unsubscribe&person_id=X&token=Y  → email agent@, show confirmation

Security: HMAC-SHA256 token on deal_id (or person_id for unsubscribe).
"""

import json
import logging
import urllib.request
import urllib.error
import urllib.parse
import os
import hmac
import html
import hashlib
import re
import base64
import boto3
from datetime import datetime, timedelta, timezone

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# ── Config ────────────────────────────────────────────────────────────────────
HMAC_SECRET         = os.environ.get("HMAC_SECRET", "")
# Previous HMAC_SECRET while it is being rotated (optional, empty = off). A token
# that matches ONLY this key is "legacy": here it is accepted for unsubscribe
# only; every other action refuses it with LINK_EXPIRED_MSG. Never used to sign.
HMAC_SECRET_OLD     = os.environ.get("HMAC_SECRET_OLD", "")
LINK_EXPIRED_MSG    = ("This link has expired. Please use the link in our most recent email, "
                       "or reply to that email and we will help.")
if not HMAC_SECRET:
    logger.error("HMAC_SECRET is not set: HMAC_SECRET links are neither signed nor accepted.")
# Dedicated key for DEAL-link tokens (?deal_id=X&token=Y): every update-form
# link generator (syndicate-dash, portfolio-deploy, deal-nudge, stale deal
# scanner) signs with it, as do New Order person tokens (old HMAC_SECRET
# ones still verify). HMAC_SECRET stays for unsubscribe and Q&A answer
# links. Read from env only -- never committed.
FORM_HMAC_SECRET    = os.environ.get("FORM_HMAC_SECRET", "")
# gg_id sign-in cookie key, shared with trades / CRMDealDetails / syndicate-dash.
# Read from env only -- never committed. Unset -> nobody counts as signed in.
IDENTITY_SECRET     = os.environ.get("IDENTITY_SECRET", "")
# Sign-in goes straight to trades' Cognito hosted UI (same URL trades
# _nav_login_url builds); trades sends them back with &sso= appended.
COGNITO_HOSTED_UI    = "https://us-east-1dsttcaqx7.auth.us-east-1.amazoncognito.com"
COGNITO_CLIENT_ID    = "71vrglkidm13jb73u7nje3d1t2"
COGNITO_REDIRECT_URI = "https://trades.graciagroup.com"
NEW_ORDER_URL        = "https://desk.graciagroup.com/update/?action=new"
WHITELIST_TAG_ID    = 3280123
SES_SENDER          = "agent@agent.graciagroup.com"
AGENT_EMAIL         = "agent@agent.graciagroup.com"
CHAD_EMAIL          = "cgracia@rainmakersecurities.com"
QA_BUCKET   = "gracia-deal-qa"
QA_SELF_URL = "https://s5qv2qkmjt2qejliwchvqukseq0wgwff.lambda-url.us-east-1.on.aws/"
QA_TEXT = {
    "accept_bid":   "Would you accept this bid?",
    "deadline":     "When is the deadline to wire funds?",
    "class":        "Are these shares common or preferred?",
    "min_max":      "What is the minimum / maximum size?",
    "shares_avail": "How many shares are available to buy?",
    "seller_fee":   "What is the seller's one-time fee?",
    "fee_structure":"Would you accept this fee structure?",
    "upfront_fee":  "Instead of man. fee / carry, would you accept an up front fee of (%):",
    "nda_l1":       "Can we conduct due diligence on the L1 manager under NDA?",
    "direct_trade": "Do you have company permission to directly transfer?",
    "data_room_avail": "Is a data room available for diligence?",
    "accept_fund":  "Would you accept a fund structure?",
    "cash_on_hand": "Do you have cash on hand?",
    "qp_accredited":"What is your investor qualification level?",
    "iqf_done":     "Have you completed the IQF with Rainmaker?",
    "on_cap_table": "Are you already on the cap table?",
    "no_data_room": "Do you need access to a data room to commit?",
    "accept_common":"Would you accept common shares?",
    "move_bid_up":  "Would you move your bid up?",
    "fund_exemption": "What is the fund exemption — 3(c)(1) or 3(c)(7)?",
    "max_ticket":    "What is the maximum ticket you can take?",
    "min_ticket":    "What is the minimum ticket?",
    "est_valuation": "What is the estimated valuation?",
    "still_active":  "Is this order still active?",
}
STILL_ACTIVE_YES = "Yes, still active"
STILL_ACTIVE_NO  = "No longer available"
STILL_ACTIVE_THROTTLE_DAYS = 7


def qa_question_text(qid, gp_alloc=False, answerer_role=None):
    if qid == "est_valuation" and gp_alloc:
        return "What is the round valuation (pre-money)?"
    if qid == "deadline" and answerer_role == "buyer":
        return "How long is your buy order open?"
    return QA_TEXT.get(qid, qid)


def qa_email_q_line(qid, bid_amount, bid_size, sell_deal, gp_alloc=False, answerer_role=None):
    """One question line in the Q&A email sent to the answerer."""
    if qid == "accept_bid" and bid_amount:
        size_txt = f" for ${bid_size}" if bid_size else ""
        if sell_deal:
            return (f"- Would you accept a bid of ${bid_amount}/share (gross){size_txt}?\n"
                    "    (Gross = what the buyer pays. Your proceeds are net of commission.)")
        return f"- Would you bid ${bid_amount}/share (gross){size_txt}?"
    return f"- {qa_question_text(qid, gp_alloc, answerer_role)}"


def fmt_dollars_answer(a):
    """'2000000' -> '$2,000,000'; non-numeric answers pass through unchanged."""
    try:
        v = float(str(a).replace(",", "").replace("$", "").strip())
    except (ValueError, TypeError):
        return a
    return f"${v:,.0f}" if v == int(v) else f"${v:,.2f}"

QA_ANSWER = {
    "accept_bid":    {"type": "offer"},
    "deadline":      {"type": "date"},
    "class":         {"type": "choice", "options": ["Common", "Preferred", "Both"]},
    "min_max":       {"type": "text"},
    "shares_avail":  {"type": "number"},
    "seller_fee":    {"type": "text"},
    "fee_structure": {"type": "fees"},
    "upfront_fee":   {"type": "bool"},
    "nda_l1":        {"type": "bool"},
    "direct_trade":  {"type": "bool"},
    "data_room_avail": {"type": "bool"},
    "accept_fund":   {"type": "bool"},
    "cash_on_hand":  {"type": "bool"},
    "qp_accredited": {"type": "choice", "options": ["Qualified Purchaser", "Qualified Client", "Accredited", "None of these"]},
    "iqf_done":      {"type": "bool"},
    "on_cap_table":  {"type": "bool"},
    "no_data_room":  {"type": "bool"},
    "accept_common": {"type": "bool"},
    "move_bid_up":   {"type": "offer"},
    "fund_exemption": {"type": "choice", "options": ["3(c)(1)", "3(c)(7)", "Other", "Don't know"]},
    "max_ticket":    {"type": "dollars"},
    "min_ticket":    {"type": "dollars"},
    "est_valuation": {"type": "text"},
    "still_active":  {"type": "choice", "options": [STILL_ACTIVE_YES, STILL_ACTIVE_NO]},
}
TRADES_URL          = "https://trades.graciagroup.com"
PIPELINE_JWT_BUCKET = "pipeline-token"
PIPELINE_JWT_KEY    = "pipeline-jwt.json"

GROSS_FIELD       = "custom_label_3064339"
NET_FIELD         = "custom_label_3064369"
GROSS_CLEAR_FAIL_MSG = "Gross price did NOT clear — clear manually in Pipeline"
GROSS_CLEAR_UNVERIFIED_MSG = "Gross clear could not be verified (Pipeline read failed) — check deal in Pipeline"
MIN_SIZE_FIELD    = "custom_label_3065488"
MAX_SIZE_FIELD    = "custom_label_3064645"
MIN_TRANSACTION_SIZE = 250000
SIZE_PER_SHARE_MSG = ("Minimum and Maximum Size are the total dollar amount of the transaction, not the price "
                      "per share. Put the price per share in the price field above.")
DEADLINE_LABEL = "Deadline to Wire"
DEADLINE_HELP_HTML = ('<div style="font-size:12px;color:#666;margin-top:6px;line-height:1.45">'
                      "The last day a buyer's money can arrive, not the closing date. "
                      "Please enter your real deadline.</div>")
DEADLINE_PAST_MSG = "The deadline can't be in the past. Please pick a new date."
DEADLINE_PASSED_NOTICE = ("The deadline on this deal has passed. Set a new one, check the terms below and click "
                          "Confirm / Update, or cancel the deal.")


def deadline_is_past(raw) -> bool:
    """True when a stored/posted deadline is before today everywhere in the US (12h UTC slack,
    same rule as syndicate-dash's deadline gate). Blank or unreadable = False."""
    try:
        d = datetime.strptime(str(raw or "").strip()[:10].replace("/", "-"), "%Y-%m-%d").date()
    except ValueError:
        return False
    return d < (datetime.now(timezone.utc) - timedelta(hours=12)).date()


MIN_SIZE_MSG = ("Our minimum transaction size is $250,000 (enter 250000). "
                "If your transaction is smaller than that, we are not able "
                "to act on it at this time.")
SIZE_ORDER_MSG = "Minimum Size cannot be larger than Maximum Size."
MGMT_FEE_FIELD    = "custom_label_3940558"
CARRY_FIELD       = "custom_label_3940559"
LAYERS_FIELD      = "custom_label_3938743"
FUND_EXEMPT_FIELD = "custom_label_4006089"
SELLER_ROLE_FIELD = "custom_label_3938748"
SR_NEW_ALLOCATION_ID = 7020357   # Seller Role: GP — syndicating new allocation
NEXUS_FIELD       = "custom_label_3751449"
NEXUS_DIRECT_ID   = 6460632
CP_DIRECT_FIELD   = "custom_label_3065662"
CP_DIRECT_YES_ID  = 5080984
REVENUE_TYPE_COMMISSION_ID = 1027   # Pipeline native revenue_type_id for "Commission"
DEADLINE_FIELD    = "custom_label_4006402"
LAST_CONFIRMED_FIELD = "custom_label_4012491"  # date: last time the client confirmed the deal is live (write YYYY-MM-DD)
# Visibility (sell deals): dropdown; blank/unknown = All investors.
VISIBILITY_FIELD = "custom_label_4013323"
VIS_ALL = 7223456          # "All Investors"
VIS_INTERESTED = 7223457   # "Interested investors only"
VIS_PRIVATE = 7223458      # "Private"
VIS_LABELS = {VIS_ALL: "All investors", VIS_INTERESTED: "Interested investors only", VIS_PRIVATE: "Private"}
VISIBILITY_OVERRIDES_KEY = "visibility-overrides.json"   # in full-pipeline-cache; this Lambda is its only writer
VISIBILITY_OVERRIDE_MAX_AGE = timedelta(hours=3)
SELLER_FEE_FIELD  = "custom_label_3940560"
EST_VAL_FIELD     = "custom_label_4009563"  # stored in billions, like COMPANY_VAL_FIELD
SERIES_FIELD      = "custom_label_3064333"
PREFERRED_CLASS_ID = 5077834
SERIES_OPTS = [(5077840, "Seed"), (5077843, "A"), (5077846, "B"), (5077849, "C"),
               (5077852, "D"), (5077855, "E"), (5077858, "F"), (5077861, "G"),
               (5077864, "H"), (5077867, "I"), (6539216, "N"), (5077918, "Mixed"),
               (5077870, "Other (See Notes)"), (5077837, "N/A")]
SHARE_COUNT_FIELD = "custom_label_3070843"
SHARE_CLASS_FIELD = "custom_label_3064330"
REFRESH_FIELD     = "custom_label_3994687"
DEAL_TYPE_FIELD   = "custom_label_1958"
DATA_ROOM_FIELD   = "custom_label_3952402"
DATA_ROOM_YES_ID  = 7038265
DATA_ROOM_NO_ID   = 7038266
STRUCTURE_FIELD   = "custom_label_3064360"
COMPANY_PPS_FIELD = "custom_label_3064363"
COMPANY_VAL_FIELD = "custom_label_3790429"
HIIVE_ASK_FIELD  = "custom_label_3997297"
HIIVE_BID_FIELD  = "custom_label_3997298"
HIIVE_PRICE_FIELD = "custom_label_3999575"
HIIVE_ASK_DATE_FIELD = "custom_label_3997299"
HIIVE_BID_DATE_FIELD = "custom_label_3997300"
DIRECT_STRUCTURE_ID  = 6250090
SPV_STRUCTURE_ID     = 5077906
FORWARD_STRUCTURE_ID = 5077903
# New Order structure choices per side: posted value -> (label, STRUCTURE_FIELD ids).
NEW_ORDER_STRUCTURES = {
    "sell": {"6250090": ("Direct shares",    [DIRECT_STRUCTURE_ID]),
             "5077906": ("SPV / fund units", [SPV_STRUCTURE_ID]),
             "5077903": ("Forward contract", [FORWARD_STRUCTURE_ID])},
    "buy":  {"6250090": ("Direct", [DIRECT_STRUCTURE_ID]),
             "5077906": ("SPV",    [SPV_STRUCTURE_ID]),
             "6250090,5077906": ("Either", [DIRECT_STRUCTURE_ID, SPV_STRUCTURE_ID])},
}
# One-line description under each New Order structure radio.
NEW_ORDER_STRUCTURE_DESCS = {
    "sell": {"6250090": "You are the registered shareholder with permission from the company to sell your shares to a new buyer, who will join the cap table of the company under their own name.",
             "5077906": "You're selling units or LP interests in a vehicle that holds the shares — including an SPV that sits directly on the cap table, or a new allocation you're syndicating.",
             "5077903": "A contract to deliver shares later; no transfer today."},
    "buy":  {"6250090": "You'll own the company's shares in your own name or entity.",
             "5077906": "You'll buy units in a vehicle that holds the shares (single- or multi-layer).",
             "6250090,5077906": "Show me both."},
}
# Sell deals left as Direct: seller text matching this gets a mismatch flag in Chad's email.
STRUCTURE_MISMATCH_RE = re.compile(r"\b(spv|special purpose|fund|units?|lp interest|syndicat\w*|allocation|sponsor)\b", re.I)
# Sell-deal structure override (&as= / structure_override): key -> STRUCTURE_FIELD id.
STRUCTURE_KEY_IDS = {"direct": DIRECT_STRUCTURE_ID, "spv": SPV_STRUCTURE_ID, "forward": FORWARD_STRUCTURE_ID}
STRUCTURE_ID_KEYS = {v: k for k, v in STRUCTURE_KEY_IDS.items()}
STRUCTURE_KEY_LABELS = {k: NEW_ORDER_STRUCTURES["sell"][str(v)][0] for k, v in STRUCTURE_KEY_IDS.items()}
CLOSED_STAGE_NAMES   = {"obsolete", "lost", "won", "trade broken"}
NEW_ORDER_GUARD_SECS = 600   # double-submit window for New Order creates
SELL_TYPE_ID      = 5011675
BUY_TYPE_ID       = 5077819

OBSOLETE_STAGE_ID = 2348038
FIRM_STAGE_ID     = 111800
INQUIRY_STAGE_ID  = 2109142
HOLD_STAGE_ID     = 2094373

# Signed-in New Order for an email with no Pipeline person yet: pipeline-agent
# creates trades sign-ups within a few minutes, so refresh before giving up.
ACCOUNT_WAIT_TRIES = 12
ACCOUNT_WAIT_SECS  = 15

# New Order attestation, per side. The exact text shown is stored in S3.
ATTEST_TEXT = {
    "buy":  "I confirm I am an accredited investor and the information I provide is accurate.",
    "sell": "I confirm I own, or am authorized to sell, these securities, and the information I provide is accurate.",
}

BLOCKBOOK_URL = "https://desk.graciagroup.com/blockbook/"
SAVED_NOTE    = "Saved. It can take up to an hour to appear on trades and Blockbook."
ANTHROPIC_SELL_MSG = "Received — we'll review and confirm before listing."
ANTHROPIC_SELL_LINE = "Anthropic sell: kept on Hold"


# ── Helpers ───────────────────────────────────────────────────────────────────

def get_jwt():
    s3  = boto3.client('s3')
    obj = s3.get_object(Bucket=PIPELINE_JWT_BUCKET, Key=PIPELINE_JWT_KEY)
    return json.loads(obj['Body'].read())['jwt']


def make_token(id_value: int) -> str:
    """HMAC_SECRET token (unsubscribe, Q&A answer links). Empty HMAC_SECRET ->
    "" (never signs with an empty key; such a link never verifies)."""
    if not HMAC_SECRET:
        return ""
    return _sign(HMAC_SECRET, id_value)


def _sign(secret: str, id_value) -> str:
    sig = hmac.new(secret.encode(), str(id_value).encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(sig).decode().rstrip("=")


def _matches(secret: str, id_value, token: str) -> bool:
    """True only for a non-empty key and token that match."""
    return bool(secret) and bool(token) and hmac.compare_digest(_sign(secret, id_value), token)


def is_legacy_token(id_value, token: str) -> bool:
    """Token signed with HMAC_SECRET_OLD and NOT the current HMAC_SECRET.
    Off when either key is empty."""
    token = token or ""
    return (bool(HMAC_SECRET) and _matches(HMAC_SECRET_OLD, id_value, token)
            and not _matches(HMAC_SECRET, id_value, token))


def make_deal_token(deal_id) -> str:
    """Deal-link token: signed with FORM_HMAC_SECRET (falls back to
    HMAC_SECRET only if FORM_HMAC_SECRET is not configured; "" if neither is)."""
    key = FORM_HMAC_SECRET or HMAC_SECRET
    return _sign(key, deal_id) if key else ""


def verify_deal_token(deal_id, token: str) -> bool:
    """Accepts a deal token signed with FORM_HMAC_SECRET or the current
    HMAC_SECRET. A legacy (HMAC_SECRET_OLD) token is refused: deal writes never
    take one (callers show LINK_EXPIRED_MSG via is_legacy_token)."""
    token = token or ""
    return _matches(FORM_HMAC_SECRET, deal_id, token) or _matches(HMAC_SECRET, deal_id, token)


def verify_token(id_value: int, token: str) -> bool:
    """Current HMAC_SECRET only (fail closed when it is empty)."""
    return _matches(HMAC_SECRET, id_value, token or "")


def bad_link_msg(id_value, token: str, default: str) -> str:
    """Error text for a token that failed verification: the expired-link text
    when it is a legacy token, else the caller's usual message."""
    return LINK_EXPIRED_MSG if is_legacy_token(id_value, token) else default


def make_new_token(pid, sso_email: str = "") -> str:
    """New-order token, signed with FORM_HMAC_SECRET. Token links sign
    "new:{pid}"; a signed-in (gg_id) page also binds the email
    ("new-sso:{pid}:{email}") so the POST knows how they arrived."""
    if sso_email:
        return _sign(FORM_HMAC_SECRET, f"new-sso:{pid}:{sso_email.lower()}")
    key = FORM_HMAC_SECRET or HMAC_SECRET
    return _sign(key, f"new:{pid}") if key else ""


def verify_new_token(pid, token: str, sso_email: str = "") -> bool:
    """Token links: FORM_HMAC_SECRET or the current HMAC_SECRET. A legacy
    (HMAC_SECRET_OLD) token never creates an order. Signed-in tokens were only
    ever minted with FORM_HMAC_SECRET."""
    token = token or ""
    if sso_email:
        return bool(FORM_HMAC_SECRET) and hmac.compare_digest(
            _sign(FORM_HMAC_SECRET, f"new-sso:{pid}:{sso_email.lower()}"), token)
    return _matches(FORM_HMAC_SECRET, f"new:{pid}", token) or _matches(HMAC_SECRET, f"new:{pid}", token)


def _get_cookie(event, name):
    """Read a cookie value from a payload-v2 request, else None."""
    for c in (event.get("cookies") or []):
        if c.startswith(name + "="):
            return c.split("=", 1)[1]
    hdr = (event.get("headers") or {}).get("cookie", "")
    for c in hdr.split(";"):
        c = c.strip()
        if c.startswith(name + "="):
            return c.split("=", 1)[1]
    return None


def cognito_url(path: str = "login", dest: str = NEW_ORDER_URL) -> str:
    """Cognito hosted-UI URL (login or signup) carrying dest as base64url state."""
    state = base64.urlsafe_b64encode(dest.encode()).decode().rstrip("=")
    return (f"{COGNITO_HOSTED_UI}/{path}"
            f"?client_id={COGNITO_CLIENT_ID}&response_type=code&scope=openid+email"
            f"&redirect_uri={COGNITO_REDIRECT_URI}"
            f"&state={urllib.parse.quote(state, safe='')}")


def verify_sso_handoff(token: str):
    """Email from trades' _make_handoff_token (base64url "email|exp|hexsig",
    sig = HMAC-SHA256(IDENTITY_SECRET, "email|exp")) if the sig matches and
    exp is in the future, else None. Never raises."""
    if not (IDENTITY_SECRET and token):
        return None
    try:
        decoded = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
        email, exp, sig = decoded.rsplit("|", 2)
        expected = hmac.new(IDENTITY_SECRET.encode(), f"{email}|{exp}".encode(),
                            hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig) or int(exp) <= _utcnow().timestamp():
            return None
        return email.strip() or None
    except Exception:
        return None


def make_handoff_token(email: str) -> str:
    """Trades-format sso handoff (same as trades _make_handoff_token): base64url
    "email|exp|hexsig", sig = HMAC-SHA256(IDENTITY_SECRET, "email|exp"), 1h."""
    exp = int(_utcnow().timestamp()) + 3600
    sig = hmac.new(IDENTITY_SECRET.encode(), f"{email}|{exp}".encode(),
                   hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{email}|{exp}|{sig}".encode()).decode().rstrip("=")


def is_anthropic_sell(sell: bool, company_name: str, deal_name: str, linked: bool) -> bool:
    """Sell deal on Anthropic: linked company name, or the deal name for
    Other-company (unlinked) deals, contains "anthropic" (any case)."""
    name = company_name if linked else deal_name
    return bool(sell) and "anthropic" in (name or "").lower()


def _contact_company_id(contact: dict):
    contact = contact or {}
    return contact.get("company_id") or (contact.get("company") or {}).get("id")


def seller_landing_url(deal_id, email: str, person: dict) -> str:
    """Blockbook sso link for a seller's success page (trades if no email).
    &welcome=1 when deals.json has no other Sell Order deal linked to this
    person or anyone at their company."""
    if not (email and IDENTITY_SECRET):
        return TRADES_URL
    pid = str((person or {}).get("id") or "")
    pcid = _contact_company_id(person)
    returning = False
    try:
        obj = boto3.client("s3").get_object(Bucket="full-pipeline-cache", Key="deals.json")
        data = json.loads(obj["Body"].read())
        deals_list = data if isinstance(data, list) else (data.get("deals") or [])
    except Exception as e:
        logger.warning(f"seller landing: deals.json unreadable, treating as first-time: {e}")
        deals_list = []
    for d in deals_list:
        if str(d.get("id")) == str(deal_id):
            continue
        types = (d.get("custom_fields") or {}).get(DEAL_TYPE_FIELD)
        types = types if isinstance(types, list) else [types]
        if SELL_TYPE_ID not in [int(t) for t in types if str(t).strip().isdigit()]:
            continue
        contact = d.get("primary_contact") or {}
        cpid = d.get("primary_contact_id") or contact.get("id")
        if (pid and str(cpid) == pid) or (pcid and str(_contact_company_id(contact)) == str(pcid)):
            returning = True
            break
    url = f"{BLOCKBOOK_URL}?sso={urllib.parse.quote(make_handoff_token(email), safe='')}"
    return url if returning else url + "&welcome=1"


def make_identity_cookie(email: str) -> str:
    """gg_id cookie, same format as trades _make_identity_cookie."""
    sig = hmac.new(IDENTITY_SECRET.encode(), email.encode(), hashlib.sha256).hexdigest()
    val = base64.urlsafe_b64encode(f"{email}|{sig}".encode()).decode().rstrip("=")
    return f"gg_id={val}; Max-Age=31536000; Domain=.graciagroup.com; Path=/; Secure; SameSite=Lax"


def read_identity_email(event):
    """Verified email from the gg_id cookie (base64url "email|hexsig",
    HMAC-SHA256 with IDENTITY_SECRET), or None. Mirrors chadgracia/trades
    _read_identity_email. Never raises."""
    if not IDENTITY_SECRET:
        return None
    raw = _get_cookie(event or {}, "gg_id")
    if not raw:
        return None
    try:
        decoded = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
        email, sig = decoded.rsplit("|", 1)
        expected = hmac.new(IDENTITY_SECRET.encode(), email.encode(),
                            hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return None
        return email.strip() or None
    except Exception:
        return None


def _tag_ids(person) -> set:
    out = set()
    for t in (person.get("predefined_contacts_tag_ids") or []):
        try: out.add(int(t))
        except (ValueError, TypeError): pass
    return out


def find_people_by_email(email: str, jwt) -> list:
    """Pipeline people whose email (any slot) matches, via one live lookup.
    Falls back to the people_index.json portfolio-deploy resolves gg_id
    sign-ins with when the live lookup finds nobody."""
    target = (email or "").strip().lower()
    if not target:
        return []
    matches = []
    res = call_pipeline_api("GET", f"/people.json?conditions[person_email]={urllib.parse.quote(target)}&per_page=25", jwt=jwt)
    if res["status"] == 200 and isinstance(res["data"], dict):
        for p in res["data"].get("entries") or []:
            slots = {(p.get(f) or "").strip().lower() for f in ("email", "email2", "home_email")}
            if target in slots:
                matches.append(p)
    if not matches:
        try:
            obj = boto3.client("s3").get_object(Bucket="full-pipeline-cache", Key="people_index.json")
            idx_id = json.loads(obj["Body"].read()).get("by_email", {}).get(target)
        except Exception as e:
            logger.warning(f"people_index lookup failed: {e}")
            idx_id = None
        if idx_id:
            got = call_pipeline_api("GET", f"/people/{idx_id}.json", jwt=jwt)
            if got["status"] == 200 and isinstance(got["data"], dict) and got["data"].get("id"):
                matches.append(got["data"])
    return matches


def pick_person(matches: list) -> dict:
    """Whitelist-tagged person first, else the most recently updated."""
    pool = [p for p in matches if WHITELIST_TAG_ID in _tag_ids(p)] or matches
    return max(pool, key=lambda p: str(p.get("updated_at") or ""))


def _person_name(person: dict) -> str:
    return ((person.get("full_name") or "").strip()
            or f"{person.get('first_name') or ''} {person.get('last_name') or ''}".strip())


def _utcnow():
    return datetime.now(timezone.utc)


def new_order_lock_age(s3, key: str):
    """Seconds since the New Order lock at key was written, or None if absent."""
    try:
        obj = s3.get_object(Bucket=QA_BUCKET, Key=key)
    except Exception:
        return None
    try:
        created = datetime.fromisoformat(json.loads(obj["Body"].read())["created_at"])
    except Exception:
        created = obj.get("LastModified")
    if not created:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return (_utcnow() - created).total_seconds()


def open_orders_for(pid: int, cid: int, type_id: int) -> list:
    """Ids of the person's live (not Obsolete/Lost/Won/Trade Broken) deals for
    this company and side, from the deals.json snapshot. [] on any error."""
    try:
        obj = boto3.client("s3").get_object(Bucket="full-pipeline-cache", Key="deals.json")
        data = json.loads(obj["Body"].read())
        deals_list = data if isinstance(data, list) else (data.get("deals") or [])
    except Exception as e:
        logger.warning(f"new-order: open-order check skipped, deals.json unreadable: {e}")
        return []
    out = []
    for d in deals_list:
        contact = d.get("primary_contact_id") or (d.get("primary_contact") or {}).get("id")
        if str(contact) != str(pid) or (d.get("company") or {}).get("id") != cid:
            continue
        types = (d.get("custom_fields") or {}).get(DEAL_TYPE_FIELD)
        types = types if isinstance(types, list) else [types]
        if type_id not in [int(t) for t in types if str(t).strip().isdigit()]:
            continue
        stage = d.get("deal_stage") or {}
        if stage.get("id") == OBSOLETE_STAGE_ID or (stage.get("name") or "").strip().lower() in CLOSED_STAGE_NAMES:
            continue
        out.append(d.get("id"))
    return out


def call_pipeline_api(method, endpoint, payload=None, jwt=None):
    base = "https://api.pipelinecrm.com/api/v3"
    url  = f"{base}{endpoint}"
    headers = {
        "Authorization": f"Bearer {jwt}",
        "Content-Type":  "application/json"
    }
    data = json.dumps(payload).encode() if payload else None
    req  = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return {"status": r.status, "data": json.loads(r.read().decode())}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "data": e.read().decode()}
    except Exception as e:
        return {"status": 500, "data": str(e)}


NEXUS_OK_LINE   = "Nexus: Direct \u00b7 CP Direct?: Yes \u00b7 Revenue Type: Commission"
NEXUS_FAIL_LINE = "Nexus / CP Direct? NOT set, fix in Pipeline"


def _single_select_is(value, want):
    """True when a single-select value equals want: int, numeric string, or one-item list."""
    if isinstance(value, list):
        if len(value) != 1:
            return False
        value = value[0]
    try:
        return int(str(value).strip()) == want
    except (ValueError, TypeError):
        return False


def _nexus_cp_ok(deal):
    cf = (deal or {}).get("custom_fields") if isinstance(deal, dict) else None
    if not isinstance(cf, dict):
        return False
    return (_single_select_is(cf.get(NEXUS_FIELD), NEXUS_DIRECT_ID)
            and _single_select_is(cf.get(CP_DIRECT_FIELD), CP_DIRECT_YES_ID))


def ensure_nexus_cp_direct(deal_id, created, jwt):
    """New Order self-check: if the create response does not show Nexus = Direct and
    CP Direct? = Yes, PUT them once. Returns True when they are confirmed set.
    Best effort: never raises, never changes the client's response."""
    try:
        if _nexus_cp_ok(created):
            return True
        cf = created.get("custom_fields") if isinstance(created, dict) else None
        cf = cf if isinstance(cf, dict) else {}
        before = (cf.get(NEXUS_FIELD), cf.get(CP_DIRECT_FIELD))
        res = call_pipeline_api("PUT", f"/deals/{deal_id}.json",
                                {"deal": {"custom_fields": {NEXUS_FIELD: NEXUS_DIRECT_ID,
                                                            CP_DIRECT_FIELD: CP_DIRECT_YES_ID}}}, jwt=jwt)
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        acf = data.get("custom_fields") if isinstance(data.get("custom_fields"), dict) else {}
        after = (acf.get(NEXUS_FIELD), acf.get(CP_DIRECT_FIELD))
        ok = res.get("status") in (200, 201) and _nexus_cp_ok(data)
        logger.error(f"nexus-check: deal {deal_id} create left Nexus/CP Direct? = {before}; "
                     f"PUT {res.get('status')} -> {after} ({'fixed' if ok else 'STILL NOT SET'})")
        return ok
    except Exception as e:
        logger.error(f"nexus-check: deal {deal_id} self-check failed: {e}")
        return False


def publish_fresh_deal(deal_id, jwt):
    """Write the just-updated deal to s3://full-pipeline-cache/deal-fresh/{id}.json so Blockbook
    (syndicate-dash) can overlay it before the hourly deals.json snapshot catches up.
    Best effort: one attempt, never raises, never affects the response."""
    try:
        res = call_pipeline_api("GET", f"/deals/{deal_id}.json", jwt=jwt)
        deal = res.get("data")
        if res.get("status") != 200 or not isinstance(deal, dict) or not deal.get("id"):
            print(f"deal-fresh: skipped deal {deal_id}: GET returned {res.get('status')}")
            return
        boto3.client("s3").put_object(
            Bucket="full-pipeline-cache", Key=f"deal-fresh/{deal_id}.json",
            ContentType="application/json",
            Body=json.dumps({"fetched_at": datetime.now(timezone.utc).isoformat(), "deal": deal}),
        )
    except Exception as e:
        print(f"deal-fresh: failed for deal {deal_id}: {e}")


def normalize_visibility(v) -> int:
    """Pipeline/posted Visibility value -> one of the three option ids; anything else -> VIS_ALL."""
    try:
        if isinstance(v, (list, tuple)):
            v = v[0] if len(v) == 1 else None
        if v is None or isinstance(v, bool) or str(v).strip() == "":
            return VIS_ALL
        n = int(float(str(v).strip()))
    except (ValueError, TypeError, OverflowError):
        return VIS_ALL
    return n if n in VIS_LABELS else VIS_ALL


def visibility_radios_html(current: int, company: str, company_span_id: str = "") -> str:
    """'Who can see this deal?' radio group (sell side). company '' -> 'this company'."""
    co = html.escape(company) if company else "this company"
    if company_span_id:
        co = f'<span id="{company_span_id}">{co}</span>'
    sub = '<span style="display:inline-block;font-size:12px;color:#888;margin:2px 0 0 22px;">{}</span>'
    opts = [
        (VIS_ALL, "All investors", ""),
        (VIS_INTERESTED, f"Only investors already interested in {co}",
         sub.format("Alerted only to buyers already following this company. Not in the newsletter or listings.")),
        (VIS_PRIVATE, "Private", sub.format("Not shown or sent to anyone.")),
    ]
    radios = "".join(
        f'<label style="font-weight:normal;display:block;"><input type="radio" name="visibility" value="{vid}"'
        f'{" checked" if vid == current else ""}> {label}{"<br>" + sl if sl else ""}</label>'
        for vid, label, sl in opts)
    return ('<label>Who can see this deal?</label>'
            f'<div style="display:flex;flex-direction:column;gap:10px;margin-top:6px;">{radios}</div>')


def write_visibility_override(deal_id, vis):
    """Read-modify-write s3://full-pipeline-cache/visibility-overrides.json with
    {deal_id: {"v": vis, "at": now}}, dropping entries older than 3 hours.
    Best effort: one log line on failure, never raises. A failed read (other
    than a missing file) writes nothing, so other deals' entries are never lost."""
    try:
        s3 = boto3.client("s3")
        try:
            data = json.loads(s3.get_object(Bucket="full-pipeline-cache", Key=VISIBILITY_OVERRIDES_KEY)["Body"].read())
        except Exception as e:
            if (getattr(e, "response", None) or {}).get("Error", {}).get("Code") not in ("NoSuchKey", "404"):
                raise
            data = {}
        if not isinstance(data, dict):
            data = {}
        now = _utcnow()
        kept = {}
        for k, rec in data.items():
            try:
                at = datetime.fromisoformat(str(rec["at"]).replace("Z", "+00:00"))
                if at.tzinfo is None:
                    at = at.replace(tzinfo=timezone.utc)
                if now - at <= VISIBILITY_OVERRIDE_MAX_AGE:
                    kept[k] = rec
            except Exception:
                pass
        kept[str(deal_id)] = {"v": int(vis), "at": now.isoformat()}
        s3.put_object(Bucket="full-pipeline-cache", Key=VISIBILITY_OVERRIDES_KEY,
                      ContentType="application/json", Body=json.dumps(kept))
    except Exception as e:
        print(f"visibility-overrides: write failed for deal {deal_id}: {type(e).__name__}: {e}")


def confirmed_today() -> str:
    """LAST_CONFIRMED_FIELD write value: today's UTC date as YYYY-MM-DD."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def put_deal_confirmed(deal_id, deal_payload: dict, jwt):
    """PUT deal_payload with LAST_CONFIRMED_FIELD = today added to its custom
    fields (same PUT). If that PUT fails, log it and retry once without the
    field, so the stamp can never block or fail the client's save."""
    stamped = dict(deal_payload)
    stamped["custom_fields"] = {**(deal_payload.get("custom_fields") or {}), LAST_CONFIRMED_FIELD: confirmed_today()}
    result = call_pipeline_api("PUT", f"/deals/{deal_id}.json", {"deal": stamped}, jwt=jwt)
    if result["status"] == 200:
        return result
    logger.error(f"last-confirmed: PUT with {LAST_CONFIRMED_FIELD} failed for deal {deal_id}: "
                 f"{result['status']} {str(result['data'])[:300]}; retrying without it")
    return call_pipeline_api("PUT", f"/deals/{deal_id}.json", {"deal": deal_payload}, jwt=jwt)


def send_email(to_address: str, subject: str, body: str, html: str = None):
    ses = boto3.client("ses", region_name="us-east-1")
    body_block = {"Text": {"Data": body}}
    if html:
        body_block["Html"] = {"Data": html}
    ses.send_email(
        Source=f'"Chad Gracia" <cgracia@graciagroup.com>',
        Destination={"ToAddresses": [to_address]},
        Message={
            "Subject": {"Data": subject},
            "Body":    body_block
        },
        ReplyToAddresses=[CHAD_EMAIL],
    )


EMAIL_WRAPPER_STYLE = (
    "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,"
    "Helvetica,Arial,sans-serif;max-width:720px;margin:0 auto;padding:24px;"
    "color:#1f2937;font-size:14px;line-height:1.5;"
)
EMAIL_LINK_STYLE = "color:#2563eb;text-decoration:none;font-weight:500;"


def email_html(inner: str) -> str:
    return f'<div style="{EMAIL_WRAPPER_STYLE}">{inner}</div>'


def parse_cf(cf, field):
    v = cf.get(field)
    if isinstance(v, list):
        return v[0] if v else None
    return v


def structure_key(raw) -> str:
    """Stored STRUCTURE_FIELD value (id, numeric string or list) -> "direct" / "spv" / "forward", else ""."""
    for v in (raw if isinstance(raw, list) else [raw]):
        try:
            k = STRUCTURE_ID_KEYS.get(int(float(str(v))))
        except (ValueError, TypeError):
            continue
        if k:
            return k
    return ""


def valid_structure_override(raw) -> str:
    """Posted/queried override -> a STRUCTURE_KEY_IDS key, else ""."""
    k = (raw or "").strip().lower()
    return k if k in STRUCTURE_KEY_IDS else ""


_CORP_WORDS = {"inc", "incorporated", "corp", "corporation", "co", "llc", "ltd", "technologies",
               "technology", "industries", "labs", "ai", "holdings", "group"}


def normalize_company_name(name: str) -> str:
    """Lowercase, strip punctuation, drop trailing corporate words."""
    s = re.sub(r"['.]", "", (name or "").lower())
    words = re.sub(r"[^a-z0-9]+", " ", s).split()
    while words and words[-1] in _CORP_WORDS:
        words.pop()
    return " ".join(words)


def company_names_match(a: str, b: str) -> bool:
    """a, b already normalized. Equal, or one starts with the other and the
    shorter has at least 2 words or at least 6 characters."""
    if not a or not b:
        return False
    if a == b:
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    return long_.startswith(short) and (len(short.split()) >= 2 or len(short) >= 6)


def similar_companies(typed: str, companies: dict, limit: int = 5) -> list:
    """[(cid, name)] from companies {cid: name} whose normalized name matches typed's."""
    t = normalize_company_name(typed)
    if not t:
        return []
    hits = [(cid, name) for cid, name in companies.items()
            if company_names_match(t, normalize_company_name(name))]
    hits.sort(key=lambda h: (normalize_company_name(h[1]) != t, h[1].lower()))
    return hits[:limit]


def email_header_company(company: str, deal_name: str, deal_id=None) -> str:
    """Update-email header company. Unlinked deals fall back to the deal name
    before the first ":" plus " (not linked)"."""
    company = (company or "").strip()
    if company:
        return company
    base = (deal_name or "").split(":", 1)[0].strip() or (f"Deal #{deal_id}" if deal_id else "Unknown company")
    return f"{base} (not linked)"


def commission_rate_for_size(size) -> float:
    """Rainmaker commission tier by deal size ($). The only tier table in this file."""
    if not size:
        return 0.05
    if size < 1_000_000:
        return 0.05
    if size < 5_000_000:
        return 0.04
    if size < 10_000_000:
        return 0.035
    return 0.025


_VAL_SUFFIX = {
    "": 1, "k": 1e3, "thousand": 1e3,
    "m": 1e6, "mm": 1e6, "mn": 1e6, "mil": 1e6, "million": 1e6,
    "b": 1e9, "bn": 1e9, "bil": 1e9, "billion": 1e9,
    "t": 1e12, "tn": 1e12, "trillion": 1e12,
}


def parse_valuation(raw):
    """Flexible valuation input ("5B", "$500M", "2.5bn", "$150,000,000") -> dollars, or None.
    Anything under $1M is treated as unparseable (a company valuation, not a price)."""
    if raw in (None, ""):
        return None
    s = str(raw).strip().lower().replace("$", "").replace(",", "").replace(" ", "")
    m = re.fullmatch(r"(\d+(?:\.\d*)?|\.\d+)([a-z]*)", s)
    if not m or m.group(2) not in _VAL_SUFFIX:
        return None
    val = float(m.group(1)) * _VAL_SUFFIX[m.group(2)]
    return round(val, 2) if val >= 1_000_000 else None


def valuation_input_error(raw):
    """Typed valuation -> None when blank or valid, VAL_UNREADABLE_MSG when
    parse_valuation can't read it at all, EST_VAL_SMALL_MSG when it reads
    but is under the $1M floor. Mirrored by the form's valErr()."""
    if raw in (None, "") or not str(raw).strip() or parse_valuation(raw) is not None:
        return None
    s = str(raw).strip().lower().replace("$", "").replace(",", "").replace(" ", "")
    m = re.fullmatch(r"(\d+(?:\.\d*)?|\.\d+)([a-z]*)", s)
    if not m or m.group(2) not in _VAL_SUFFIX:
        return VAL_UNREADABLE_MSG
    return EST_VAL_SMALL_MSG


def est_val_dollars(stored):
    """EST_VAL_FIELD value (billions) -> dollars, or None."""
    if stored in (None, ""):
        return None
    try:
        f = float(str(stored).replace(",", ""))
    except (ValueError, TypeError):
        return None
    return f * 1e9 if f > 0 else None


def est_val_is_unknown(stored) -> bool:
    """A stored EST_VAL_FIELD of exactly 0 means the seller ticked Unknown."""
    if stored in (None, ""):
        return False
    try:
        return float(str(stored).replace(",", "")) == 0
    except (ValueError, TypeError):
        return False


def seller_role_id(raw):
    if raw in (None, ""):
        return None
    try:
        return int(float(str(raw)))
    except (ValueError, TypeError):
        return None


def est_val_label(role) -> str:
    return "Round valuation (pre-money)" if seller_role_id(role) == SR_NEW_ALLOCATION_ID else "Est. valuation"


def fmt_est_val_display(stored) -> str:
    """Summary/email display of a stored EST_VAL_FIELD (billions)."""
    if est_val_is_unknown(stored):
        return "Not provided or unknown"
    return fmt_valuation(est_val_dollars(stored)) or "—"


def last_round_basis(company_rec):
    """(last-round valuation $, last-round PPS) when BOTH are positive, else None."""
    ccf = (company_rec or {}).get("custom_fields", {}) or {}
    try:
        lr_val = float(str(parse_cf(ccf, COMPANY_VAL_FIELD)).replace(",", "")) * 1e9
        lr_pps = float(str(parse_cf(ccf, COMPANY_PPS_FIELD)).replace(",", ""))
    except (ValueError, TypeError):
        return None
    return (lr_val, lr_pps) if lr_val > 0 and lr_pps > 0 else None


def fmt_implied_val(dollars) -> str:
    """>= $1B -> "~$5.2B" (trailing zeros trimmed); below -> "~$750M"."""
    if dollars >= 1e9:
        return "~$" + f"{dollars / 1e9:.1f}".rstrip("0").rstrip(".") + "B"
    return f"~${round(dollars / 1e6):,.0f}M"


def fmt_valuation(val):
    """Dollars -> "$5B" / "$750M" / "$1.25B". Empty string when missing."""
    if val in (None, ""):
        return ""
    try:
        f = float(str(val).replace(",", ""))
    except (ValueError, TypeError):
        return str(val)
    for div, suf in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(f) >= div:
            n = f"{round(f / div, 2):.2f}".rstrip("0").rstrip(".")
            return f"${n}{suf}"
    return f"${f:,.0f}"


def is_sell(cf) -> bool:
    type_ids = cf.get(DEAL_TYPE_FIELD, [])
    if isinstance(type_ids, list):
        return SELL_TYPE_ID in type_ids
    return type_ids == SELL_TYPE_ID


def fmt(val):
    """For display only — formats with thousand separators."""
    if val is None or val == "":
        return ""
    try:
        f = float(str(val).replace(",", "."))
        if f == int(f):
            return f"{int(f):,}"
        return f"{f:,.2f}"
    except Exception:
        return str(val)


def fmt_thousands(val):
    """Pre-fill a size field with thousand-separator commas for readability."""
    if val is None or val == "":
        return ""
    try:
        f = float(str(val).replace(",", ""))
        if f == int(f):
            return f"{int(f):,}"
        return f"{f:,.2f}"
    except Exception:
        return str(val)


def fmt_input(val):
    """For pre-filling numeric input fields — no thousand separators."""
    if val is None or val == "":
        return ""
    try:
        f = float(str(val).replace(",", "."))
        if f == int(f):
            return str(int(f))
        return f"{f:.2f}"
    except Exception:
        return str(val)


def html_response(body_html: str, status: int = 200, head_extra: str = "") -> dict:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "text/html; charset=utf-8"},
        "body": f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Gracia Group — Deal Update</title>
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
      background: #f5f5f5;
      color: #1a1a1a;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 24px;
    }}
    .card {{
      background: #fff;
      border-radius: 12px;
      box-shadow: 0 2px 16px rgba(0,0,0,0.08);
      padding: 40px;
      max-width: 560px;
      width: 100%;
    }}
    .logo {{
      font-size: 13px;
      font-weight: 600;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      color: #888;
      margin-bottom: 28px;
    }}
    h1 {{ font-size: 22px; font-weight: 700; margin-bottom: 6px; }}
    .subtitle {{ font-size: 14px; color: #666; margin-bottom: 28px; }}
    .field {{ margin-bottom: 20px; }}
    .field-row {{ display: flex; flex-wrap: wrap; gap: 12px; }}
    .field-row > .field {{ flex: 1 1 120px; min-width: 120px; }}
    label {{ display: block; font-size: 13px; font-weight: 600; color: #444; margin-bottom: 6px; }}
    input[type=number], input[type=text], input[type=date] {{
      width: 100%;
      padding: 10px 14px;
      border: 1px solid #ddd;
      border-radius: 8px;
      font-size: 15px;
      font-family: inherit;
      color: inherit;
      background: #fff;
      -webkit-appearance: none;
      appearance: none;
      transition: border-color 0.2s;
    }}
    input:focus {{ outline: none; border-color: #1a1a1a; }}
    .btn-row {{ display: flex; gap: 12px; margin-top: 28px; }}
    .btn-primary {{
      flex: 1;
      background: #1a1a1a;
      color: #fff;
      border: none;
      padding: 13px;
      border-radius: 8px;
      font-size: 15px;
      font-weight: 600;
      cursor: pointer;
    }}
    .btn-cancel {{
      flex: 1;
      background: #fdecec;
      color: #a03030;
      border: 1px solid #e0a8a8;
      padding: 13px;
      border-radius: 8px;
      font-size: 15px;
      cursor: pointer;
    }}
    .btn-secondary {{
      flex: 1;
      background: #fff;
      color: #1a1a1a;
      border: 1px solid #ccc;
      padding: 13px;
      border-radius: 8px;
      font-size: 15px;
      cursor: pointer;
    }}
    .btn-hold {{
      flex: 1;
      background: #fdf3d8;
      color: #8a6d1a;
      border: 1px solid #e0cf98;
      padding: 13px;
      border-radius: 8px;
      font-size: 15px;
      cursor: pointer;
    }}
    .unsub {{ text-align: center; margin-top: 24px; font-size: 12px; color: #aaa; }}
    .unsub a {{ color: #aaa; text-decoration: underline; }}
    .tooltip-icon {{
      display: inline-block;
      width: 16px; height: 16px;
      background: #ccc;
      color: #fff;
      border-radius: 50%;
      font-size: 11px;
      font-weight: 700;
      text-align: center;
      line-height: 16px;
      cursor: help;
      margin-left: 6px;
      position: relative;
    }}
    .tooltip-text {{
      display: none;
      position: absolute;
      bottom: 22px;
      left: 50%;
      transform: translateX(-50%);
      background: #333;
      color: #fff;
      padding: 6px 10px;
      border-radius: 6px;
      font-size: 12px;
      white-space: nowrap;
      z-index: 10;
    }}
    .tooltip-icon:hover .tooltip-text {{ display: block; }}
    .success-icon {{ font-size: 48px; text-align: center; margin-bottom: 16px; }}
    .countdown {{ font-size: 13px; color: #999; text-align: center; margin-top: 16px; }}
    .modal-overlay {{
      display: none;
      position: fixed;
      inset: 0;
      top: 0; left: 0; right: 0; bottom: 0;
      background: rgba(0,0,0,0.5);
      z-index: 1000;
      align-items: center;
      justify-content: center;
      padding: 16px;
    }}
    .modal-card {{
      background: #fff;
      border-radius: 12px;
      padding: 28px 24px;
      max-width: 480px;
      width: 100%;
      box-shadow: 0 8px 32px rgba(0,0,0,0.2);
    }}
    .modal-top {{
      text-align: center;
      font-size: 14px;
      color: #555;
      margin-bottom: 10px;
    }}
    .modal-heading {{
      text-align: center;
      font-size: 17px;
      font-weight: 700;
      color: #1a1a1a;
      margin-bottom: 20px;
    }}
    .modal-btn-row {{
      display: flex;
      gap: 10px;
      margin-bottom: 18px;
      flex-wrap: wrap;
    }}
    .modal-btn {{
      flex: 1 1 0;
      min-width: 110px;
      border: none;
      border-radius: 10px;
      padding: 16px 8px;
      cursor: pointer;
      text-align: center;
      font-family: inherit;
      transition: transform 0.05s, filter 0.15s;
    }}
    .modal-btn:hover {{ filter: brightness(0.95); }}
    .modal-btn:active {{ transform: translateY(1px); }}
    .modal-btn-price {{ font-size: 20px; font-weight: 700; line-height: 1.1; }}
    .modal-btn-sub {{ font-size: 12px; margin-top: 4px; opacity: 0.9; }}
    .modal-btn-light {{ background: #d4edda; color: #155724; }}
    .modal-btn-dark {{ background: #28a745; color: #fff; }}
    .modal-btn-blue {{ background: #cfe2ff; color: #084298; }}
    .modal-links {{
      display: flex;
      flex-direction: column;
      gap: 8px;
      align-items: center;
    }}
    .modal-link {{
      background: none;
      border: none;
      cursor: pointer;
      font-size: 13px;
      font-family: inherit;
      padding: 4px 8px;
      text-decoration: underline;
    }}
    .modal-link-keep {{ color: #d9534f; }}
    .modal-link-back {{ color: #666; }}
    .modal-link-lr-row {{ text-align: center; margin-bottom: 14px; }}
    .modal-link-lr {{ color: #555; font-style: italic; }}
    @media (max-width: 480px) {{
      .modal-btn-row {{ flex-direction: column; }}
      .modal-btn {{ width: 100%; }}
    }}
  </style>
  {head_extra}
</head>
<body>
  <div class="card">
    <div class="logo">Gracia Group</div>
    {body_html}
  </div>
</body>
</html>"""
    }


PRICE_OR_VAL_MSG = "Enter either a net price or an estimated valuation."

# Live hint under the Min/Max transaction size inputs. Plain string (not an
# f-string): single braces.
SIZE_HINT_JS = r"""
    <script>
    (function() {
      function hint(name) {
        var inp = document.querySelector('[name="' + name + '"]');
        var out = document.getElementById(name + '_hint');
        if (!inp || !out) return;
        function upd() {
          var raw = (inp.value || '').replace(/[$,\s]/g, '');
          if (!raw) { out.textContent = ''; return; }
          var n = Number(raw);
          if (!isFinite(n)) { out.style.color = '#b91c1c'; out.textContent = 'Enter a number, e.g. 250000.'; return; }
          var dollars = '$' + n.toLocaleString('en-US', {maximumFractionDigits: 2});
          if (n < 1000) {
            out.style.color = '#b91c1c';
            out.textContent = dollars + ' \u2014 This looks like a price per share. Enter the total dollar amount.';
          } else if (n < 250000) {
            out.style.color = '#b91c1c';
            out.textContent = dollars + ' \u2014 Our minimum transaction size is $250,000.';
          } else {
            out.style.color = '#666';
            out.textContent = dollars;
          }
        }
        inp.addEventListener('input', upd);
        upd();
      }
      hint('min_size');
      hint('max_size');
    })();
    </script>"""
ROUND_VAL_MSG = "Enter the round valuation (pre-money), e.g. 150M or 1.5B."
VAL_OR_UNKNOWN_MSG = "Enter the estimated valuation, or tick Unknown."
VAL_SHORTHAND_HINT = "Shorthand works &mdash; type 15B or 250M and we&rsquo;ll convert it."
ROUND_VAL_HINT = "The valuation of the round you&rsquo;re syndicating, before the new money. " + VAL_SHORTHAND_HINT
EST_VAL_SMALL_MSG = "That looks too small for a company valuation. Try 15B or 250M — no need to type the full number."
VAL_UNREADABLE_MSG = "We couldn't read that number. Try 15B or 250M."


def error_page(msg: str) -> dict:
    return html_response(f'<h1>Something went wrong</h1><p class="subtitle" style="margin-top:12px">{msg}</p>', 400)


# ── Form page ─────────────────────────────────────────────────────────────────

# Posted form field -> deal custom field, for re-rendering a rejected submit with entries kept.
_POSTED_CF = {"net": NET_FIELD, "gross": GROSS_FIELD, "share_count": SHARE_COUNT_FIELD,
              "share_class": SHARE_CLASS_FIELD, "series": SERIES_FIELD, "min_size": MIN_SIZE_FIELD,
              "max_size": MAX_SIZE_FIELD, "layers": LAYERS_FIELD, "fund_exemption": FUND_EXEMPT_FIELD,
              "seller_role": SELLER_ROLE_FIELD, "deadline": DEADLINE_FIELD, "seller_fee": SELLER_FEE_FIELD,
              "mgmt_fee": MGMT_FEE_FIELD, "carry": CARRY_FIELD}


def render_form(deal: dict, company_rec: dict, unsub_url: str, all_deals: list = None, new_url: str = "",
                form_error: str = "", posted: dict = None, structure_override: str = "") -> dict:
    cf           = dict(deal.get("custom_fields", {}) or {})
    if posted:
        for _pname, _fld in _POSTED_CF.items():
            if _pname in posted:
                cf[_fld] = posted.get(_pname, "").strip()
        _dr = posted.get("data_room", "").strip().lower()
        if _dr in ("yes", "no"):
            cf[DATA_ROOM_FIELD] = DATA_ROOM_YES_ID if _dr == "yes" else DATA_ROOM_NO_ID
    sell         = is_sell(cf)
    side         = "Sell" if sell else "Buy"
    company      = (deal.get("company") or {}).get("name", "")
    company_id   = (deal.get("company") or {}).get("id")
    deal_id      = deal["id"]

    # Sell deals only: &as= (or a re-rendered structure_override) renders the
    # form as if the stored structure were that one.
    stored_st_key = structure_key(cf.get(STRUCTURE_FIELD))
    st_override = valid_structure_override(structure_override or (posted or {}).get("structure_override", "")) if sell else ""
    if st_override == stored_st_key:
        st_override = ""
    if st_override:
        cf[STRUCTURE_FIELD] = [STRUCTURE_KEY_IDS[st_override]]
    order_type_html = ""
    if sell:
        _form_base = f"?deal_id={deal_id}&amp;token={make_deal_token(deal_id)}"
        _lnk = "color:#2563eb;text-decoration:none;"
        if st_override:
            _from = STRUCTURE_KEY_LABELS.get(stored_st_key, "not set")
            _ot_line = (f'Order type: <strong>{STRUCTURE_KEY_LABELS[st_override]}</strong> (changed from {_from})'
                        f' &middot; <a href="{_form_base}" style="{_lnk}">Undo</a>')
        else:
            _alts = " &middot; ".join(
                f'<a href="{_form_base}&amp;as={k}" style="{_lnk}font-size:13px;">{lbl}</a>'
                for k, lbl in STRUCTURE_KEY_LABELS.items() if k != stored_st_key)
            _ot_line = (f'Order type: <strong>{STRUCTURE_KEY_LABELS.get(stored_st_key, "Not set")}</strong>'
                        f' &middot; <a href="#" style="{_lnk}" onclick="document.getElementById(\'stChange\').style.display=\'inline\';this.style.display=\'none\';return false;">Change</a>'
                        f'<span id="stChange" style="display:none;"> {_alts}</span>')
        _direct_note = ('<p style="font-size:13px;background:#fff7ed;border:1px solid #fdba74;padding:8px 10px;'
                        'border-radius:6px;margin:6px 0 0 0;">Selling units in an SPV or fund &mdash; even one on the cap table? '
                        'Click Change and pick SPV / fund units.</p>'
                        if (not st_override and stored_st_key == "direct") else "")
        order_type_html = (
            f'<p style="font-size:14px;color:#374151;margin:12px 0 0 0;">{_ot_line}</p>{_direct_note}'
            '<p style="font-size:12px;color:#888;margin:2px 0 0 0;">Wrong order type? Click Change &mdash; '
            'please don&rsquo;t create a new order for the same deal.</p>')
    contact      = deal.get("primary_contact") or {}
    contact_name = contact.get("full_name", "")

    gross_val    = fmt_input(parse_cf(cf, GROSS_FIELD))
    net_val      = fmt_input(parse_cf(cf, NET_FIELD))
    min_val      = html.escape(fmt_thousands(parse_cf(cf, MIN_SIZE_FIELD)), quote=True)
    max_val      = html.escape(fmt_thousands(parse_cf(cf, MAX_SIZE_FIELD)), quote=True)
    mgmt_fee_val = fmt_input(parse_cf(cf, MGMT_FEE_FIELD))
    carry_val    = fmt_input(parse_cf(cf, CARRY_FIELD))
    layers_raw   = parse_cf(cf, LAYERS_FIELD)
    try:
        layers_cur = str(int(float(str(layers_raw)))) if layers_raw not in (None, "") else ""
    except (ValueError, TypeError):
        layers_cur = ""
    _LAYER_OPTS = [("", "— Select —"), ("7000228", "SPV on cap table"),
                   ("7000229", "2-Layer SPV"), ("7000230", "3-Layer SPV")]
    layers_options_html = "".join(
        f'<option value="{val}"{" selected" if val == layers_cur else ""}>{lbl}</option>'
        for val, lbl in _LAYER_OPTS
    )
    fe_raw = parse_cf(cf, FUND_EXEMPT_FIELD)
    try:
        fe_cur = str(int(float(str(fe_raw)))) if fe_raw not in (None, "") else ""
    except (ValueError, TypeError):
        fe_cur = ""
    _FE_OPTS = [("", "— Select —"), ("7200027", "3(c)(1)"), ("7200028", "3(c)(7)"), ("7201486", "Other / Non-US")]
    fe_options_html = "".join(
        f'<option value="{val}"{" selected" if val == fe_cur else ""}>{lbl}</option>'
        for val, lbl in _FE_OPTS
    )
    seller_fee_val = fmt_input(parse_cf(cf, SELLER_FEE_FIELD))
    share_val    = fmt_input(parse_cf(cf, SHARE_COUNT_FIELD))
    sc_raw = parse_cf(cf, SHARE_CLASS_FIELD)
    try:
        sc_cur = str(int(float(str(sc_raw)))) if sc_raw not in (None, "") else ""
    except (ValueError, TypeError):
        sc_cur = ""
    _SC_OPTS = [("", "— Select —"), ("5077831", "Common"), ("5077834", "Preferred"),
                ("5077912", "Mixed"), ("5077915", "Any")]
    share_class_options_html = "".join(
        f'<option value="{val}"{" selected" if val == sc_cur else ""}>{lbl}</option>'
        for val, lbl in _SC_OPTS
    )
    sr_raw = parse_cf(cf, SELLER_ROLE_FIELD)
    try:
        sr_cur = str(int(float(str(sr_raw)))) if sr_raw not in (None, "") else ""
    except (ValueError, TypeError):
        sr_cur = ""
    _SR_OPTS = [("7020357", "GP — syndicating new allocation"),
                ("7000232", "GP — facilitating LP sale"),
                ("7000231", "GP — selling own units"),
                ("7205050", "GP — selling entire SPV"),
                ("7000233", "LP — GP consent obtained"),
                ("7000234", "LP — GP consent needed"),
                ("7000235", "LP — platform holder")]
    sr_options_html = '<option value="" disabled' + ("" if sr_cur else " selected") + '>&mdash; Select &mdash;</option>' + "".join(
        f'<option value="{val}"{" selected" if val == sr_cur else ""}>{lbl}</option>'
        for val, lbl in _SR_OPTS
    )
    _dl_raw = parse_cf(cf, DEADLINE_FIELD)
    deadline_val = str(_dl_raw)[:10].replace("/", "-") if _dl_raw not in (None, "") else ""
    # The deadline as stored (not as just posted) decides the "passed" notice.
    deadline_passed = sell and deadline_is_past(parse_cf(deal.get("custom_fields") or {}, DEADLINE_FIELD))

    # Detect SPV structure
    structure_raw = parse_cf(cf, STRUCTURE_FIELD)
    SPV_STRUCTURE_ID = 5077906
    is_spv = False
    if structure_raw is not None:
        try:
            is_spv = int(float(str(structure_raw))) == SPV_STRUCTURE_ID
        except (ValueError, TypeError):
            if isinstance(structure_raw, list):
                is_spv = SPV_STRUCTURE_ID in [int(x) for x in structure_raw if x]

    # Detect Direct structure
    is_direct = False
    if structure_raw is not None:
        try:
            is_direct = int(float(str(structure_raw))) == DIRECT_STRUCTURE_ID
        except (ValueError, TypeError):
            if isinstance(structure_raw, list):
                is_direct = DIRECT_STRUCTURE_ID in [int(x) for x in structure_raw if x]

    # Read Hiive prices from company record
    hiive_bid = None
    hiive_ask = None
    hiive_bid_date = None
    hiive_ask_date = None
    hiive_price = None
    if company_rec:
        ccf = company_rec.get("custom_fields", {})
        hiive_bid = parse_cf(ccf, HIIVE_BID_FIELD)
        hiive_ask = parse_cf(ccf, HIIVE_ASK_FIELD)
        hiive_bid_date = parse_cf(ccf, HIIVE_BID_DATE_FIELD)
        hiive_ask_date = parse_cf(ccf, HIIVE_ASK_DATE_FIELD)
        hiive_price = parse_cf(ccf, HIIVE_PRICE_FIELD)

    if sell:
        price_label   = "Net Price (Before your fees and Rainmaker commission)"
        price_tooltip = "Net = the amount you receive after our commission is deducted."
        price_field   = "net"
        price_current = net_val
        if is_spv:
            price_label = "Net Price (Before your fees and Rainmaker commission, if known)"
    else:
        price_label   = "Gross Price (all-in price including commission)"
        price_tooltip = "Gross = the total price you pay, including our commission."
        price_field   = "gross"
        price_current = gross_val

    # Sell-side: market prices are gross; the seller enters net. Tier basis is
    # the stored max size, else stored shares × stored net (same as submit).
    def _num(v):
        if v in (None, ""):
            return None
        try:
            return float(str(v).replace(",", "."))
        except (ValueError, TypeError):
            return None
    sell_rate = 0.0
    if sell:
        _basis = _num(parse_cf(cf, MAX_SIZE_FIELD))
        if not _basis:
            _s_sh, _s_net = _num(parse_cf(cf, SHARE_COUNT_FIELD)), _num(parse_cf(cf, NET_FIELD))
            _basis = _s_sh * _s_net if (_s_sh and _s_net) else None
        sell_rate = commission_rate_for_size(_basis)

    def _to_net(p):
        return round(p / (1 + sell_rate), 2)

    # Market price: one displayed gross (whole dollars) and one net derived from it,
    # used by the Company Reference row and the Match Market Price button alike.
    mkt_gross = mkt_net = None
    if hiive_price:
        try:
            mkt_gross = round(float(str(hiive_price).replace(",", ".")))
            mkt_net = _to_net(mkt_gross)
        except (ValueError, TypeError):
            mkt_gross = mkt_net = None

    # Build valuation context if we have company data
    val_html = ""
    ref_bottom_html = ""
    if company_rec:
        ccf     = company_rec.get("custom_fields", {})
        lr_pps  = parse_cf(ccf, COMPANY_PPS_FIELD)
        lr_val  = parse_cf(ccf, COMPANY_VAL_FIELD)
        deal_price = float(price_current) if price_current else None
        rows = []
        if lr_pps:
            try:
                _lr_lbl = f'${float(lr_pps):,.2f}/share (gross)' if sell else f'${float(lr_pps):,.2f}/share'
                rows.append(f'<div style="display:flex;justify-content:space-between;padding:6px 0;border-bottom:1px solid #eee"><span style="color:#888">Last round price</span><span style="font-weight:500">{_lr_lbl}</span></div>')
                if deal_price and sell:
                    deal_price = deal_price * (1 + sell_rate)
                if deal_price:
                    disc = ((float(lr_pps) - deal_price) / float(lr_pps)) * 100
                    sign = "discount" if disc > 0 else "premium"
                    rows.append(f'<div style="display:flex;justify-content:space-between;padding:6px 0;border-bottom:1px solid #eee"><span style="color:#888">Your price vs last round</span><span style="font-weight:500">{abs(disc):.1f}% {sign}</span></div>')
            except (ValueError, TypeError):
                pass
        if mkt_gross is not None:
            try:
                hiive_ref_f = mkt_gross
                if sell:
                    rows.append(f'<div style="display:flex;justify-content:space-between;padding:6px 0"><span style="color:#888">Market price</span><span style="font-weight:500">${hiive_ref_f:,}/share (gross — buyer&rsquo;s all-in price incl. commission) &asymp; ${mkt_net:,.2f}/share net to you</span></div>')
                    rows.append('<div style="font-size:12px;color:#888;padding:0 0 6px 0">Market prices shown on this page are gross (what buyers pay). Your net is the amount you want after our commission and any one-time fee.</div>')
                else:
                    rows.append(f'<div style="display:flex;justify-content:space-between;padding:6px 0"><span style="color:#888">Approximate market price</span><span style="font-weight:500">${hiive_ref_f:,}/share</span></div>')
            except (ValueError, TypeError):
                pass
        ref_rows = list(rows)  # everything above the counterparty line
        # Counterparty presence. Firm-stage opposite-side deals, same company,
        # excluding this deal. Never show a zero; buyers fall back to holder count.
        try:
            _cp_count = 0
            if all_deals and company_id:
                for d in all_deals:
                    if d.get("id") == deal_id:
                        continue
                    if (d.get("deal_stage") or {}).get("id") != FIRM_STAGE_ID:
                        continue
                    if (d.get("company") or {}).get("id") != company_id:
                        continue
                    if is_sell(d.get("custom_fields", {})) == sell:
                        continue
                    _cp_count += 1
            if sell:
                # Sell orders: show buy-interest breadth (interest_people.json)
                # instead of the live buy-order count.
                _co_name = ((deal.get("company") or {}).get("name") or "").strip()
                _trk = None
                if _co_name:
                    try:
                        _t_obj = boto3.client("s3").get_object(Bucket="full-pipeline-cache", Key="interest_people.json")
                        _t_buy = (json.loads(_t_obj["Body"].read().decode("utf-8")).get("buy") or {})
                        _t_target = _co_name.lower()
                        for _tn, _tv in _t_buy.items():
                            if _tn.strip().lower() == _t_target and isinstance(_tv, list):
                                _trk = len(_tv)
                                break
                    except Exception:
                        _trk = None
                if _trk:
                    rows.append(f'<div style="display:flex;justify-content:space-between;padding:6px 0;border-bottom:1px solid #eee"><span style="color:#888">My buyers seeking {_co_name}</span><span style="font-weight:500">{_trk}</span></div>')
            elif _cp_count > 0:
                rows.append(f'<div style="display:flex;justify-content:space-between;padding:6px 0;border-bottom:1px solid #eee"><span style="color:#888">Active sellers here</span><span style="font-weight:500">{_cp_count}</span></div>')
            elif not sell:
                _h_name = ((deal.get("company") or {}).get("name") or "").strip()
                _h_count = None
                if _h_name:
                    try:
                        _h_obj = boto3.client("s3").get_object(Bucket="full-pipeline-cache", Key="holder_counts.json")
                        _h_counts = (json.loads(_h_obj["Body"].read().decode("utf-8")).get("counts") or {})
                        _h_target = _h_name.lower()
                        for _hn, _hv in _h_counts.items():
                            if _hn.strip().lower() == _h_target:
                                _h_count = _hv
                                break
                    except Exception:
                        _h_count = None
                if isinstance(_h_count, (int, float)) and _h_count > 0:
                    rows.append(f'<div style="display:flex;justify-content:space-between;padding:6px 0;border-bottom:1px solid #eee"><span style="color:#888">Holders we&rsquo;re in touch with</span><span style="font-weight:500">{int(_h_count)}</span></div>')
        except Exception as e:
            logger.warning(f"counterparty line failed: {e}")

        if is_spv and sell:
            # SPV sells: buyer-interest line stays on top; the rest collapses at the bottom.
            top_rows = rows[len(ref_rows):]
            if top_rows:
                val_html = f'''
        <div class="market-box" style="background:#f9f9f9;border-color:#ddd;color:#444;margin-bottom:24px">
          {"".join(top_rows)}
        </div>'''
            if ref_rows:
                ref_bottom_html = f'''
      <style>.ref-section summary::-webkit-details-marker {{ display:none; }}</style>
      <details class="ref-section" style="margin-bottom:20px"
        ontoggle="this.querySelector('.ref-arrow').textContent = this.open ? '\u25BE' : '\u25B8'">
        <summary style="cursor:pointer;list-style:none;font-weight:600;color:#888;padding:6px 0"><span class="ref-arrow">&#9656;</span> Company Reference</summary>
        <div class="market-box" style="background:#f9f9f9;border-color:#ddd;color:#444;margin:8px 0 0 0">
          {"".join(ref_rows)}
        </div>
      </details>'''
        elif rows:
            val_html = f'''
        <div class="market-box" style="background:#f9f9f9;border-color:#ddd;color:#444;margin-bottom:24px">
          <strong style="color:#888">Company Reference</strong>
          {"".join(rows)}
        </div>'''

    # SPV sell orders: valuation field (rules depend on Seller Role), placed after Seller Role.
    need_price_or_val = is_spv and sell
    lr_basis = last_round_basis(company_rec) if need_price_or_val else None
    est_val_block = ""
    implied_html = ""
    if need_price_or_val:
        _ev_raw_stored = parse_cf(cf, EST_VAL_FIELD)
        _ev_stored = est_val_dollars(_ev_raw_stored)
        est_val_cur = f"${int(round(_ev_stored)):,}" if _ev_stored else ""
        est_val_unk = est_val_is_unknown(_ev_raw_stored)
        if posted is not None:
            est_val_cur = html.escape(posted.get("est_valuation", "").strip(), quote=True) if "est_valuation" in posted else est_val_cur
            if "est_valuation" in posted or "est_val_unknown" in posted:
                est_val_unk = posted.get("est_val_unknown", "") == "1"
        if est_val_unk:
            est_val_cur = ""
        _grey = "font-size:12px;color:#888;margin:0 0 6px 0;"
        est_val_block = f'''
        <div class="field" id="estValField" style="margin-bottom:0;flex-basis:100%">
          <label><span id="estValLabel">Est. Valuation</span> <span style="color:#b91c1c">*</span></label>
          <p id="estValGpHint" style="{_grey}display:none">{ROUND_VAL_HINT}</p>
          <p id="estValShortHint" style="{_grey}display:none">{VAL_SHORTHAND_HINT}</p>
          <p id="estValNoLrHint" style="{_grey}display:none">We don&rsquo;t have a last-round valuation for {html.escape(company)}. If you know the valuation that corresponds to your price, enter it.</p>
          <input type="text" name="est_valuation" value="{est_val_cur}" placeholder="e.g. 15B or 250M" autocomplete="off">
          <label id="estValUnknownWrap" style="display:flex;align-items:center;gap:6px;font-weight:400;font-size:13px;margin:6px 0 0 0;cursor:pointer">
            <input type="checkbox" name="est_val_unknown" value="1"{" checked" if est_val_unk else ""} style="width:auto;margin:0"> Unknown</label>
          <p id="estValReadout" style="font-size:13px;color:#1a4a8a;font-weight:600;margin:4px 0 0 0;min-height:1em"></p>
          <p id="estValWarn" style="display:none;font-size:13px;color:#b91c1c;font-weight:600;margin:4px 0 0 0;">{EST_VAL_SMALL_MSG}</p>
          <p id="priceOrValErr" style="display:none;font-size:13px;color:#b91c1c;font-weight:600;margin:6px 0 0 0;">{PRICE_OR_VAL_MSG}</p>
        </div>'''
        implied_html = '\n        <p id="impliedVal" style="display:none;font-size:13px;color:#1a4a8a;font-weight:600;margin:4px 0 0 0;"></p>'

    spv_fields_html = ""
    if is_spv:
        data_room_field_html = ""
        if sell:
            _dr_raw = parse_cf(cf, DATA_ROOM_FIELD)
            try:
                _dr_cur = int(float(str(_dr_raw))) if _dr_raw not in (None, "") else None
            except (ValueError, TypeError):
                _dr_cur = None
            _dr_yes = " selected" if _dr_cur == DATA_ROOM_YES_ID else ""
            _dr_no  = " selected" if _dr_cur == DATA_ROOM_NO_ID else ""
            _dr_ph  = "" if _dr_cur in (DATA_ROOM_YES_ID, DATA_ROOM_NO_ID) else " selected"
            data_room_field_html = (
                '<div class="field" style="margin-bottom:0">'
                '<label>Seller Role <span style="color:#b91c1c">*</span></label>'
                '<select name="seller_role" required style="width:100%;padding:10px;'
                'border:1px solid #ccc;border-radius:6px;font-size:14px;background:#fff">'
                + sr_options_html +
                "</select></div>"
                + est_val_block +
                '<div class="field" style="margin-bottom:0">'
                '<label>' + DEADLINE_LABEL + ' <span style="color:#b91c1c">*</span></label>'
                '<input type="date" name="deadline" value="' + deadline_val + '" required>'
                + DEADLINE_HELP_HTML +
                "</div>"
                '<div class="field" style="margin-bottom:0">'
                '<label>Data Room? <span style="color:#b91c1c">*</span></label>'
                '<select name="data_room" required style="width:100%;padding:10px;'
                'border:1px solid #ccc;border-radius:6px;font-size:14px;background:#fff">'
                '<option value="" disabled' + _dr_ph + '>&mdash; Select &mdash;</option>'
                '<option value="yes"' + _dr_yes + '>Yes</option>'
                '<option value="no"' + _dr_no + '>No</option>'
                "</select></div>"
            )
        spv_fields_html = f'''
      <div style="background:#f0f7ff;border:1px solid #cce0ff;border-radius:8px;padding:14px 16px;margin-bottom:20px">
        <p style="font-size:12px;font-weight:600;text-transform:uppercase;letter-spacing:0.05em;color:#1a4a8a;margin-bottom:12px">{"SPV Terms" if sell else "Maximum Acceptable SPV Terms"}</p>
        <div class="field-row" style="margin-bottom:12px">
          <div class="field" style="margin-bottom:0">
            <label>Number of Layers <span style="color:#b91c1c">*</span></label>
            <select name="layers" required style="width:100%;padding:10px;border:1px solid #ccc;border-radius:6px;font-size:14px;background:#fff">
              {layers_options_html}
            </select>
          </div>
          <div class="field" style="margin-bottom:0">
            <label>Fund Exemption <span style="color:#b91c1c">*</span></label>
            <select name="fund_exemption" required style="width:100%;padding:10px;border:1px solid #ccc;border-radius:6px;font-size:14px;background:#fff">
              {fe_options_html}
            </select>
          </div>
          {data_room_field_html}
        </div>
        <div class="field-row">
          <div class="field" style="margin-bottom:0">
            <label>One-Time Fee (%) <span style="color:#b91c1c">*</span></label>
            <input type="number" name="seller_fee" value="{seller_fee_val}" step="0.1" min="0" required placeholder="e.g. 5">
          </div>
          <div class="field" style="margin-bottom:0">
            <label>Mgmt Fee (%) <span style="color:#b91c1c">*</span></label>
            <input type="number" name="mgmt_fee" value="{mgmt_fee_val}" step="0.1" min="0" required placeholder="e.g. 2">
          </div>
          <div class="field" style="margin-bottom:0">
            <label>Carry (%) <span style="color:#b91c1c">*</span></label>
            <input type="number" name="carry" value="{carry_val}" step="0.1" min="0" required placeholder="e.g. 20">
          </div>
        </div>
      </div>'''

    # ── Pricing-nudge popup state (computed server-side) ─────────────
    # existing_price: current net (sell) or gross (buy), as float or None
    existing_price = None
    try:
        if price_current not in (None, ""):
            existing_price = float(str(price_current).replace(",", "."))
    except (ValueError, TypeError):
        existing_price = None

    # Anchor: opposite side of the user — what the counterparty is offering, layered
    # across Hiive and same-company mirror deals from the book.
    # Sell user → bid side (max of hiive_bid and best mirror bid).
    # Buy user  → ask side (min of hiive_ask and best mirror ask).
    hiive_component = None
    raw_h = hiive_bid if sell else hiive_ask
    if raw_h not in (None, ""):
        try:
            hiive_component = float(str(raw_h).replace(",", "."))
        except (ValueError, TypeError):
            hiive_component = None

    mirror_component = None
    if all_deals and company_id:
        mirror_is_sell = not sell
        mirror_field = NET_FIELD if mirror_is_sell else GROSS_FIELD
        candidates = []
        for d in all_deals:
            if d.get("id") == deal_id:
                continue
            if (d.get("deal_stage") or {}).get("id") != FIRM_STAGE_ID:
                continue
            if (d.get("company") or {}).get("id") != company_id:
                continue
            d_cf = d.get("custom_fields", {})
            if is_sell(d_cf) != mirror_is_sell:
                continue
            raw_price = parse_cf(d_cf, mirror_field)
            if raw_price in (None, ""):
                continue
            try:
                p = float(str(raw_price).replace(",", "."))
            except (ValueError, TypeError):
                continue
            if p > 0:
                candidates.append(p)
        if candidates:
            mirror_component = max(candidates) if sell else min(candidates)

    sources = [v for v in (hiive_component, mirror_component) if v is not None]
    hiive_anchor = None
    anchor_verb = None
    if sources:
        hiive_anchor = max(sources) if sell else min(sources)
        anchor_verb = "bidding" if sell else "listing"

    # lr_pps: last-round price per share from company record
    lr_pps_val = None
    if company_rec:
        try:
            raw_lr = parse_cf(company_rec.get("custom_fields", {}), COMPANY_PPS_FIELD)
            if raw_lr not in (None, ""):
                lr_pps_val = float(str(raw_lr).replace(",", "."))
        except (ValueError, TypeError):
            lr_pps_val = None

    def _better(p, pct):
        # Side-aware "X% better than p"
        return p * (1 - pct / 100.0) if sell else p * (1 + pct / 100.0)

    def _worse_than(my, opp):
        # sell: my implied gross (net × (1 + rate)) > their bid is worse; buy: my gross < their ask is worse
        return (my * (1 + sell_rate) > opp) if sell else (my < opp)

    def _fill(gross_p, label, color):
        # Popup button. Sell forms fill the NET equivalent of a gross market-based price.
        if sell:
            return {"price": _to_net(gross_p),
                    "display": f"&asymp; ${_to_net(gross_p):,.2f}/share net to you",
                    "label": f"{label} (${gross_p:,.2f} gross)", "color": color}
        return {"price": round(gross_p, 2), "label": label, "color": color}

    popup_variant = None
    popup_buttons = []
    popup_top = ""
    popup_heading = ""
    popup_keep = ""

    if existing_price is None:
        if hiive_anchor is not None:
            popup_variant = 3
            popup_heading = "Without a price, we can't find a match!"
            popup_keep = "Submit without price"
            popup_top = f"Others are {anchor_verb} at ${hiive_anchor:,.2f}" + (" (gross — buyer&rsquo;s all-in price incl. commission)" if sell else "")
            popup_buttons = [
                _fill(hiive_anchor * 0.90, "10% below", "blue"),
                _fill(hiive_anchor,        "Match",     "dark"),
                _fill(hiive_anchor * 1.10, "10% above", "blue"),
            ]
        elif lr_pps_val is not None:
            popup_variant = 3
            popup_heading = "Without a price, we can't find a match!"
            popup_keep = "Submit without price"
            popup_buttons = [
                _fill(_better(lr_pps_val, 20), "20% better than last round", "light"),
                _fill(_better(lr_pps_val, 10), "10% better than last round", "dark"),
                _fill(lr_pps_val,              "Last round price",           "blue"),
            ]
        else:
            popup_variant = None
    elif hiive_anchor is not None and _worse_than(existing_price, hiive_anchor):
        popup_variant = 1
        popup_top = f"Others are {anchor_verb} at ${hiive_anchor:,.2f}" + (" (gross — buyer&rsquo;s all-in price incl. commission)" if sell else "")
        popup_heading = "Improve your chances of finding a match:"
        popup_keep = f"Keep ${existing_price:,.2f}" + (" net" if sell else "")
        popup_buttons = [
            _fill(hiive_anchor * 0.90, "10% below", "blue"),
            _fill(hiive_anchor,        "Match",     "dark"),
            _fill(hiive_anchor * 1.10, "10% above", "blue"),
        ]
    else:
        popup_variant = 2
        popup_heading = "Improve your chances of finding a match:"
        popup_keep = f"Keep ${existing_price:,.2f}"
        popup_buttons = [
            {"price": round(_better(existing_price, 20), 2), "label": "20% better", "color": "light"},
            {"price": round(_better(existing_price, 10), 2), "label": "10% better", "color": "dark"},
            {"price": round(_better(existing_price, 5),  2), "label": "5% better",  "color": "blue"},
        ]

    modal_html = ""
    popup_script = ""
    if popup_variant:
        btns_html = "".join(
            f'<button type="button" class="modal-btn modal-btn-{b["color"]}" data-price="{b["price"]:.2f}">'
            f'<div class="modal-btn-price">{b.get("display") or "${:,.2f}".format(b["price"])}</div>'
            f'<div class="modal-btn-sub">{b["label"]}</div>'
            f'</button>'
            for b in popup_buttons
        )
        top_html = f'<div class="modal-top">{popup_top}</div>' if popup_top else ""

        show_lr_link = (
            lr_pps_val is not None
            and (popup_variant == 1 or (popup_variant == 3 and hiive_anchor is not None))
        )
        lr_link_html = ""
        if show_lr_link:
            lr_verb = "list" if sell else "bid"
            if sell:
                lr_fill = _to_net(lr_pps_val)
                lr_text = (f'Or {lr_verb} at last round price: ${lr_pps_val:,.2f} (gross) '
                           f'&asymp; ${lr_fill:,.2f}/share net to you')
            else:
                lr_fill = lr_pps_val
                lr_text = f'Or {lr_verb} at last round price: ${lr_pps_val:,.2f}'
            lr_link_html = (
                f'<div class="modal-link-lr-row">'
                f'<button type="button" class="modal-link modal-link-lr" id="modalLrBtn" '
                f'data-price="{lr_fill:.2f}">'
                f'{lr_text}'
                f'</button></div>'
            )

        modal_html = f"""
    <div class="modal-overlay" id="priceModalOverlay" role="dialog" aria-modal="true">
      <div class="modal-card">
        {top_html}
        <div class="modal-heading">{popup_heading}</div>
        <div class="modal-btn-row">{btns_html}</div>
        {lr_link_html}
        <div class="modal-links">
          <button type="button" class="modal-link modal-link-keep" id="modalKeepBtn">{popup_keep}</button>
          <button type="button" class="modal-link modal-link-back" id="modalBackBtn">Go back and set price manually</button>
        </div>
      </div>
    </div>"""

        popup_script = f"""
    <script>
    (function() {{
      var form = document.querySelector('form');
      if (!form) return;
      var priceInput = form.querySelector('[name="{price_field}"]');
      var initialPrice = priceInput ? priceInput.value : '';
      var overlay = document.getElementById('priceModalOverlay');
      if (!overlay) return;
      var bypass = false;

      function mainConfirmBtn() {{
        var btns = form.querySelectorAll('button[name="submit_action"][value="confirm"]');
        // Last confirm button is the main "Confirm / Update" (the Hiive match button, if present, is earlier)
        return btns[btns.length - 1];
      }}
      function submitConfirm() {{
        bypass = true;
        var b = mainConfirmBtn();
        if (b) b.click(); else form.submit();
      }}
      function hideModal() {{ overlay.style.display = 'none'; }}

      form.addEventListener('submit', function(e) {{
        if (bypass) return;
        var s = e.submitter;
        if (s && (s.value === 'cancel' || s.value === 'hold' || s.value === 'still_active')) return;
        // SPV sell orders: a valuation stands in for a price, so no nudge.
        var valInput = form.querySelector('[name="est_valuation"]');
        if (valInput && valInput.value.trim()) return;
        var cur = priceInput ? priceInput.value : '';
        if (cur === initialPrice) {{
          e.preventDefault();
          overlay.style.display = 'flex';
        }}
      }});

      overlay.querySelectorAll('.modal-btn').forEach(function(btn) {{
        btn.addEventListener('click', function() {{
          if (priceInput) priceInput.value = btn.getAttribute('data-price');
          hideModal();
          submitConfirm();
        }});
      }});

      var lrBtn = document.getElementById('modalLrBtn');
      if (lrBtn) lrBtn.addEventListener('click', function() {{
        if (priceInput) priceInput.value = lrBtn.getAttribute('data-price');
        hideModal();
        submitConfirm();
      }});

      var keep = document.getElementById('modalKeepBtn');
      if (keep) keep.addEventListener('click', function() {{ hideModal(); submitConfirm(); }});

      var back = document.getElementById('modalBackBtn');
      if (back) back.addEventListener('click', function() {{
        hideModal();
        if (priceInput) {{ priceInput.focus(); try {{ priceInput.select(); }} catch (err) {{}} }}
      }});

      document.addEventListener('keydown', function(e) {{
        if (e.key === 'Escape' && overlay.style.display === 'flex') hideModal();
      }});
    }})();
    </script>"""

    # Build Hiive match button
    hiive_btn_html = ""
    if mkt_gross is not None and not is_spv:
        try:
            hiive_mkt = mkt_gross
            show_match = False
            if sell and (existing_price is None or hiive_mkt < existing_price * (1 + sell_rate)):
                show_match = True
            elif not sell and (existing_price is None or hiive_mkt > existing_price):
                show_match = True
            if show_match and sell:
                hiive_net = mkt_net
                hiive_btn_html = f"""
        <button type="button"
          onclick="document.querySelector('[name={price_field}]').value='{hiive_net:.2f}'"
          style="width:100%;margin-bottom:10px;background:#e8f4e8;color:#2a6a2a;border:1px solid #a8d4a8;
                 border-radius:8px;padding:11px;font-size:14px;font-weight:600;cursor:pointer;">
          ⚡ Match Market Price: ${hiive_mkt:,}/share (gross — buyer&rsquo;s all-in price incl. commission) &asymp; ${hiive_net:,.2f}/share net to you
        </button>"""
            elif show_match:
                hiive_btn_html = f"""
        <button type="button"
          onclick="document.querySelector('[name={price_field}]').value='{hiive_mkt}'"
          style="width:100%;margin-bottom:10px;background:#e8f4e8;color:#2a6a2a;border:1px solid #a8d4a8;
                 border-radius:8px;padding:11px;font-size:14px;font-weight:600;cursor:pointer;">
          ⚡ Match Market Price: ${hiive_mkt:,}/share (before commission)
        </button>"""
        except (ValueError, TypeError):
            pass

    price_or_val_script = ""
    share_count_html = f'''
        <div class="field" style="margin-bottom:0">
          <label>Number of Shares</label>
          <input type="number" name="share_count" value="{share_val}" step="1" placeholder="e.g. 100000">
        </div>'''
    series_html = ""
    series_script = ""
    if need_price_or_val:
        share_count_html = ""  # SPV sells don't collect share count; stored value is left alone
        _ser_raw = parse_cf(cf, SERIES_FIELD)
        try:
            _ser_cur = int(float(str(_ser_raw))) if _ser_raw not in (None, "") else None
        except (ValueError, TypeError):
            _ser_cur = None
        _pref = sc_cur == str(PREFERRED_CLASS_ID)
        _ser_opts = '<option value="">&mdash; Select &mdash;</option>' + "".join(
            f'<option value="{sid}"{" selected" if sid == _ser_cur else ""}>{lbl}</option>'
            for sid, lbl in SERIES_OPTS
        )
        series_html = f'''
        <div class="field" id="seriesField" style="margin-bottom:0{"" if _pref else ";display:none"}">
          <label>Series (for our records only &mdash; not shown to buyers)</label>
          <select name="series"{"" if _pref else " disabled"} style="width:100%;padding:10px;border:1px solid #ccc;border-radius:6px;font-size:14px;background:#fff">
            {_ser_opts}
          </select>
        </div>'''
        series_script = f"""
    <script>
    (function() {{
      var cls = document.querySelector('[name="share_class"]');
      var box = document.getElementById('seriesField');
      if (!cls || !box) return;
      var sel = box.querySelector('select');
      cls.addEventListener('change', function() {{
        var on = cls.value === '{PREFERRED_CLASS_ID}';
        box.style.display = on ? '' : 'none';
        sel.disabled = !on;
      }});
    }})();
    </script>"""
        price_or_val_script = f"""
    <script>
    (function() {{
      var form = document.querySelector('form');
      if (!form) return;
      var p = form.querySelector('[name="{price_field}"]');
      var v = form.querySelector('[name="est_valuation"]');
      var err = document.getElementById('priceOrValErr');
      var out = document.getElementById('estValReadout');
      var warn = document.getElementById('estValWarn');
      var role = form.querySelector('[name="seller_role"]');
      var unk = form.querySelector('[name="est_val_unknown"]');
      var box = document.getElementById('estValField');
      var lbl = document.getElementById('estValLabel');
      var gpHint = document.getElementById('estValGpHint');
      var noLrHint = document.getElementById('estValNoLrHint');
      var shortHint = document.getElementById('estValShortHint');
      var unkWrap = document.getElementById('estValUnknownWrap');
      var implied = document.getElementById('impliedVal');
      var GP = '{SR_NEW_ALLOCATION_ID}';
      var LRV = {json.dumps(lr_basis[0] if lr_basis else None)}, LRP = {json.dumps(lr_basis[1] if lr_basis else None)};
      var MSG = {{priceOrVal: {json.dumps(PRICE_OR_VAL_MSG)}, round: {json.dumps(ROUND_VAL_MSG)}, valOrUnk: {json.dumps(VAL_OR_UNKNOWN_MSG)},
                 small: {json.dumps(EST_VAL_SMALL_MSG)}, unreadable: {json.dumps(VAL_UNREADABLE_MSG)}}};
      var SUF = {{'': 1, k: 1e3, thousand: 1e3, m: 1e6, mm: 1e6, mn: 1e6, mil: 1e6, million: 1e6,
                 b: 1e9, bn: 1e9, bil: 1e9, billion: 1e9, t: 1e12, tn: 1e12, trillion: 1e12}};
      function blank(el) {{ return !el || !el.value.trim(); }}
      // Mirrors parse_valuation, without the $1M floor (so small values can be flagged).
      function parseVal(raw) {{
        var s = String(raw || '').toLowerCase().replace(/[$,\\s]/g, '');
        var m = s.match(/^(\\d+(?:\\.\\d*)?|\\.\\d+)([a-z]*)$/);
        if (!m || !Object.prototype.hasOwnProperty.call(SUF, m[2])) return null;
        var n = parseFloat(m[1]) * SUF[m[2]];
        return n > 0 ? n : null;
      }}
      // Mirrors fmt_valuation: $5B / $750M / $1.25B
      function fmtVal(f) {{
        var u = [[1e12, 'T'], [1e9, 'B'], [1e6, 'M'], [1e3, 'K']];
        for (var i = 0; i < u.length; i++)
          if (f >= u[i][0]) return '$' + (Math.round(f / u[i][0] * 100) / 100) + u[i][1];
        return '$' + f.toLocaleString('en-US', {{maximumFractionDigits: 2}});
      }}
      // Plain digits get $ and commas as they type; shorthand (150M, 1.5B) is left as typed.
      function reformat() {{
        var raw = v.value;
        if (/[a-z]/i.test(raw)) {{
          // Shorthand: add $ and uppercase a short suffix (25b -> $25B); words are left as typed.
          var sm = raw.match(/^([$]?)([0-9.,]*)([a-z]{{1,2}})$/i);
          if (sm && /^(k|m|b|t|mm|mn|bn|tn)$/i.test(sm[3]) && (sm[3] !== sm[3].toUpperCase() || !sm[1])) {{
            var at = v.selectionStart == null ? raw.length : v.selectionStart;
            v.value = '$' + sm[2] + sm[3].toUpperCase();
            if (document.activeElement === v) v.setSelectionRange(at + (sm[1] ? 0 : 1), at + (sm[1] ? 0 : 1));
          }}
          return;
        }}
        var pos = v.selectionStart == null ? raw.length : v.selectionStart;
        var sig = raw.slice(0, pos).replace(/[^0-9.]/g, '').length;
        var clean = raw.replace(/[^0-9.]/g, '');
        var dot = clean.indexOf('.');
        if (dot >= 0) clean = clean.slice(0, dot + 1) + clean.slice(dot + 1).replace(/[.]/g, '');
        if (!clean) {{ v.value = ''; return; }}
        var ip = dot >= 0 ? clean.slice(0, dot) : clean;
        var fp = dot >= 0 ? clean.slice(dot) : '';
        var formatted = '$' + ip.replace(/[0-9](?=([0-9]{{3}})+$)/g, '$&,') + fp;
        var i = 0, c = 0;
        while (i < formatted.length && c < sig) {{ if (/[0-9.]/.test(formatted[i])) c++; i++; }}
        v.value = formatted;
        if (document.activeElement === v) v.setSelectionRange(i, i);
      }}
      // Mirrors valuation_input_error: null (blank/valid), unreadable, or too small.
      function valErr() {{
        var raw = v ? v.value : '';
        if (!String(raw).trim()) return null;
        var s = String(raw).toLowerCase().replace(/[$,\\s]/g, '');
        var m = s.match(/^(\\d+(?:\\.\\d*)?|\\.\\d+)([a-z]*)$/);
        if (!m || !Object.prototype.hasOwnProperty.call(SUF, m[2])) return MSG.unreadable;
        var n = parseVal(raw);
        return (n === null || n < 1e6) ? MSG.small : null;
      }}
      function showWarn(on) {{
        if (!warn) return;
        var e = on ? valErr() : null;
        if (e) warn.textContent = e;
        warn.style.display = e ? 'block' : 'none';
      }}
      // Mirrors fmt_implied_val: >= $1B "~$5.2B", below "~$750M".
      function fmtImplied(f) {{
        if (f >= 1e9) return '~$' + (Math.round(f / 1e8) / 10) + 'B';
        return '~$' + Math.round(f / 1e6).toLocaleString('en-US') + 'M';
      }}
      function isGp() {{ return !!role && role.value === GP; }}
      function netNum() {{ var n = parseFloat(p ? p.value : ''); return n > 0 ? n : null; }}
      function valHidden() {{ return !isGp() && LRV !== null && netNum() !== null; }}
      function unkOn() {{ return !!unk && unk.checked && !unk.disabled; }}
      function valNum() {{ var n = parseVal(v && !v.disabled ? v.value : ''); return n !== null && n >= 1e6 ? n : null; }}
      // Seller Role / price drive the label, hints, Unknown box and implied line.
      // A hidden field is disabled (not posted), so its stored value is never cleared.
      function sync() {{
        if (!v) return;
        var gp = isGp(), hide = valHidden();
        if (box) box.style.display = hide ? 'none' : '';
        if (lbl) lbl.textContent = gp ? 'Round Valuation (pre-money)' : 'Est. Valuation';
        if (gpHint) gpHint.style.display = gp ? '' : 'none';
        if (noLrHint) noLrHint.style.display = (!gp && LRV === null) ? '' : 'none';
        if (shortHint) shortHint.style.display = gp ? 'none' : '';
        if (unkWrap) unkWrap.style.display = gp ? 'none' : 'flex';
        if (unk) unk.disabled = hide || gp;
        v.disabled = hide || unkOn();
        if (implied) {{
          implied.style.display = hide ? 'block' : 'none';
          implied.textContent = hide ? 'Implied valuation at your price: ' + fmtImplied(LRV * (netNum() / LRP)) : '';
        }}
      }}
      function update() {{
        if (!v) return;
        var n = parseVal(v.value);
        if (out) out.textContent = (n && !v.disabled) ? '= ' + fmtVal(n) : '';
        showWarn(!v.disabled);
        if (err) err.style.display = 'none';
      }}
      function fail(msg, el) {{
        if (err) {{ err.textContent = msg; err.style.display = 'block'; }}
        if (el) el.focus();
      }}
      if (v) {{
        v.addEventListener('input', function() {{ reformat(); update(); }});
        if (unk) unk.addEventListener('change', function() {{ if (unk.checked) v.value = ''; sync(); update(); }});
        if (role) role.addEventListener('change', function() {{ sync(); update(); }});
        if (p) p.addEventListener('input', function() {{ sync(); update(); }});
        sync();
        update();
      }}
      form.addEventListener('submit', function(e) {{
        var s = e.submitter;
        if (s && (s.value === 'cancel' || s.value === 'hold' || s.value === 'still_active')) return;
        sync();
        var msg = null, focusEl = v;
        if (!v || v.disabled || !valErr()) {{
          if (isGp()) {{ if (valNum() === null) msg = MSG.round; }}
          else if (blank(p) && valNum() === null) {{ msg = MSG.priceOrVal; focusEl = p; }}
          else if (!valHidden() && valNum() === null && !unkOn()) msg = MSG.valOrUnk;
        }}
        if (msg) {{
          e.preventDefault();
          e.stopImmediatePropagation();
          if (warn) warn.style.display = 'none';
          fail(msg, focusEl);
        }} else if (v && !v.disabled && valErr()) {{
          e.preventDefault();
          e.stopImmediatePropagation();
          if (err) err.style.display = 'none';
          showWarn(true);
          v.focus();
        }} else if (err) {{
          err.style.display = 'none';
        }}
      }});
    }})();
    </script>"""

    summary_current = (deal.get("summary") or "").strip()
    summary_display = summary_current if summary_current else "No public notes on file yet."
    visibility_html = ""
    if sell:
        _vis_src = (posted["visibility"] if posted and "visibility" in posted
                    else (deal.get("custom_fields") or {}).get(VISIBILITY_FIELD))
        visibility_html = f'<div class="field">{visibility_radios_html(normalize_visibility(_vis_src), company)}</div>'
    # Direct sells have no SPV terms block; one that carries a deadline still needs
    # a way to move it (the SPV block has its own required deadline field).
    direct_deadline_html = ""
    if sell and not is_spv and deadline_val:
        direct_deadline_html = (
            '<div class="field"><label>' + DEADLINE_LABEL + ' <span style="color:#b91c1c">*</span></label>'
            '<input type="date" name="deadline" value="' + html.escape(deadline_val, quote=True) + '" required>'
            + DEADLINE_HELP_HTML + '</div>')
    form_html = f"""
    <h1>{side} Order: {company}</h1>
    <p class="subtitle">Hello{f" {contact_name.split()[0]}" if contact_name else ""}! Please review and update your deal details below.</p>
    {order_type_html}
    {f'<p style="background:#fef2f2;border:1px solid #fecaca;color:#b91c1c;font-weight:600;font-size:14px;border-radius:8px;padding:10px 14px;margin:12px 0 0 0;">{form_error} Nothing was saved &mdash; your entries are kept below.</p>' if form_error else ''}

    {f'<p id="deadlinePassed" style="background:#fff7ed;border:1px solid #fdba74;color:#9a3412;font-weight:600;font-size:14px;border-radius:8px;padding:10px 14px;margin:12px 0 0 0;">{DEADLINE_PASSED_NOTICE}</p>' if deadline_passed else ''}

    {val_html}

    <form method="POST">
      <input type="hidden" name="deal_id" value="{deal_id}"><input type="hidden" name="token" value="{make_deal_token(deal_id)}">{f'<input type="hidden" name="structure_override" value="{st_override}">' if st_override else ''}

      <div style="display:flex;gap:12px;margin-bottom:20px;">
        <button type="submit" name="submit_action" value="hold" class="btn-hold" formnovalidate
          onclick="return confirm('Put this deal on hold?')">
          ⏸ Put on Hold</button>
        <button type="submit" name="submit_action" value="cancel" class="btn-cancel" formnovalidate
          onclick="return confirm('Cancel and remove this deal? This cannot be undone.')">
          ✕ Cancel — Remove Deal</button>
      </div>

      <div class="field">
        <label>{price_label}</label>
        <input type="number" name="{price_field}" value="{price_current}" step="any" placeholder="e.g. 45.50">{implied_html}
      </div>

      {hiive_btn_html}

      <div class="field-row" style="margin-bottom:20px">{share_count_html}
        <div class="field" style="margin-bottom:0">
          <label>Share Class <span style="color:#b91c1c">*</span></label>
          <select name="share_class" required style="width:100%;padding:10px;border:1px solid #ccc;border-radius:6px;font-size:14px;background:#fff">
            {share_class_options_html}
          </select>
        </div>{series_html}
      </div>

      <div class="field-row" style="margin-bottom:20px">
        <div class="field" style="margin-bottom:0">
          <label>Minimum Transaction Size (total $) <span style="color:#b91c1c">*</span></label>
          <input type="text" inputmode="numeric" name="min_size" value="{min_val}" step="1" placeholder="e.g. 250000" required>
          <p id="min_size_hint" style="font-size:12px;font-weight:600;margin:4px 0 0 0;"></p>
          <p style="font-size:12px;color:#888;margin:4px 0 0 0;">Buyers searching below this amount won't see your deal.</p>
        </div>
        <div class="field" style="margin-bottom:0">
          <label>Maximum Transaction Size (total $) <span style="color:#b91c1c">*</span></label>
          <input type="text" inputmode="numeric" name="max_size" value="{max_val}" step="1" placeholder="e.g. 1000000" required>
          <p id="max_size_hint" style="font-size:12px;font-weight:600;margin:4px 0 0 0;"></p>
        </div>
      </div>
      <p style="font-size:12px;color:#888;margin:-14px 0 20px 0;">Total dollar amount of the transaction, not the price per share. Minimum $250,000.</p>

      <div class="field">
        <label>Current Public Notes</label>
        <div style="background:#f7f7f7;border:1px solid var(--line);border-radius:9px;padding:12px 14px;font-size:13px;color:#666;white-space:pre-wrap;line-height:1.5;">{summary_display}</div>
      </div>

      <div class="field">
        <label>Notes</label>
        <p style="font-size:12px;color:#888;margin:-2px 0 6px 0;">See anything to add or correct above? Tell us here and we'll review and update the public notes.</p>
        <input type="text" name="comments" value="{html.escape((posted or {}).get("comments", "").strip(), quote=True)}" placeholder="">
      </div>

      {spv_fields_html}{direct_deadline_html}{ref_bottom_html}

      {visibility_html}

      <div class="btn-row">
        <button type="submit" name="submit_action" value="confirm" class="btn-primary">✓ Confirm / Update</button>
        <button type="submit" name="submit_action" value="cancel" class="btn-cancel" formnovalidate>✕ Cancel — Remove Deal</button>
      </div>
      {'' if deadline_passed else """<div class="btn-row" style="margin-top:12px">
        <button type="submit" name="submit_action" value="still_active" class="btn-secondary" formnovalidate>Still active — no changes</button>
      </div>"""}
    </form>

    {f'<div class="unsub" style="margin-bottom:6px;"><a href="{new_url}">＋ Add a new buy or sell order</a></div>' if new_url else ''}
    <div class="unsub">
      <a href="{unsub_url}">Unsubscribe from deal update reminders</a>
    </div>
    <p style="text-align:center;font-size:11px;color:#bbb;margin-top:16px;">
      Reference only. Not an offer to buy or sell securities.
    </p>
    {modal_html}
    {price_or_val_script}{series_script}
    {popup_script}{SIZE_HINT_JS}
    """
    return html_response(form_html)


# ── Success page ──────────────────────────────────────────────────────────────

def success_page(message: str, subtitle: str = None, dest: str = None) -> dict:
    """dest: a Blockbook sso link for sellers; None keeps the trades redirect."""
    subtitle = subtitle or "Your update has been received. We'll be in touch if we need anything else."
    url = dest or TRADES_URL
    to_blockbook = url.startswith(BLOCKBOOK_URL)
    button = (f'<div class="actions" style="margin-top:16px"><a href="{html.escape(url)}" class="btn-primary" '
              f'style="display:inline-block;text-decoration:none;text-align:center;">Go to Blockbook →</a></div>'
              if to_blockbook else "")
    html_body = f"""
    <div class="success-icon">✓</div>
    <h1 style="text-align:center">{message}</h1>
    <p class="subtitle" style="text-align:center;margin-top:8px">{subtitle}</p>
    <p class="subtitle" style="text-align:center;margin-top:8px">{SAVED_NOTE}</p>
    {button}
    <div class="countdown" id="cd">Redirecting to {"Blockbook" if to_blockbook else "the marketplace"} in <span id="n">3</span> seconds…</div>
    <script>
      var n = 3;
      var el = document.getElementById('n');
      var iv = setInterval(function() {{
        n--;
        el.textContent = n;
        if (n <= 0) {{ clearInterval(iv); window.location.href = {json.dumps(url)}; }}
      }}, 1000);
    </script>
    """
    return html_response(html_body)


# ── New Order pages ───────────────────────────────────────────────────────────

NEW_ORDER_CACHE_TTL = 15 * 60
_new_order_cache = {"at": 0.0, "companies": None}

# Person custom fields whose dropdown options are the traded issuers.
NEW_ORDER_INTEREST_LABEL_IDS = (3322093, 3759156)   # Buy Interest, Sell Interest
# Company custom fields that only issuers carry (investor firms leave them blank).
NEW_ORDER_ISSUER_FIELDS = (
    "custom_label_3999575",  # Hiive Price
    "custom_label_3790429",  # LR Val
    "custom_label_3064363",  # LR PPS
    "custom_label_3826032",  # LR Date
    "custom_label_3999603",  # Catalyst
)


def _new_order_name_key(name) -> str:
    return " ".join(str(name or "").split()).lower()


def _new_order_has_value(v) -> bool:
    if isinstance(v, str):
        return bool(v.strip())
    return v not in (None, [], {}, 0)


def _new_order_s3_json(key):
    obj = boto3.client("s3").get_object(Bucket="full-pipeline-cache", Key=key)
    return json.loads(obj["Body"].read())


def _new_order_deal_companies() -> dict:
    companies = {}
    try:
        data = _new_order_s3_json("deals.json")
        deals_list = data if isinstance(data, list) else (data.get("deals") or [])
        for d in deals_list:
            c = d.get("company") or {}
            cid, cname = c.get("id"), (c.get("name") or "").strip()
            if cid and cname:
                companies[cid] = cname
    except Exception as e:
        logger.warning(f"new-order: failed to load deals.json: {e}")
    return companies


def _new_order_interest_names() -> set:
    names = set()
    try:
        jwt = get_jwt()
    except Exception as e:
        logger.warning(f"new-order: failed to load JWT for interest labels: {e}")
        return names
    for label_id in NEW_ORDER_INTEREST_LABEL_IDS:
        try:
            resp = call_pipeline_api("GET", f"/admin/person_custom_field_labels/{label_id}.json", jwt=jwt)
            data = resp.get("data")
            if resp.get("status") != 200 or not isinstance(data, dict):
                raise ValueError(f"status {resp.get('status')}: {str(data)[:200]}")
            entries = (data.get("entry") or data).get("custom_field_label_dropdown_entries", [])
            for e in entries:
                n = (e.get("name") or "").strip()
                if n:
                    names.add(n)
        except Exception as e:
            logger.warning(f"new-order: failed to load interest label {label_id}: {e}")
    return names


def _new_order_restricted_ids():
    try:
        data = _new_order_s3_json("restricted-issuers.json")
        return {int(c["id"]) for c in (data.get("companies") or []) if c.get("id")}
    except Exception as e:
        logger.warning(f"new-order: restricted-issuers.json unavailable, filter skipped: {e}")
        return None


def _new_order_drop_restricted(companies: dict) -> dict:
    restricted = _new_order_restricted_ids()
    if not restricted:
        return companies
    return {cid: n for cid, n in companies.items() if cid not in restricted}


def load_new_order_companies() -> dict:
    """{company id: name} for the New Order dropdown: companies on a deal in deals.json, plus
    companies.json records matching a Buy/Sell Interest option or carrying an issuer field,
    minus restricted-issuers.json. Cached per warm container for NEW_ORDER_CACHE_TTL."""
    now = datetime.now(timezone.utc).timestamp()
    cached = _new_order_cache["companies"]
    if cached and now - _new_order_cache["at"] < NEW_ORDER_CACHE_TTL:
        return dict(cached)

    companies = {}
    for cid, n in _new_order_deal_companies().items():
        try:
            companies[int(cid)] = n
        except (TypeError, ValueError):
            continue

    try:
        records = _new_order_s3_json("companies.json").get("companies") or []
    except Exception as e:
        logger.warning(f"new-order: failed to load companies.json, using deals.json only: {e}")
        return _new_order_drop_restricted(companies)

    by_id, by_name = {}, {}
    for c in records:
        try:
            cid = int(c.get("id"))
        except (TypeError, ValueError):
            continue
        name = (c.get("name") or "").strip()
        if not name:
            continue
        by_id[cid] = (name, c.get("custom_fields") or {})
        by_name.setdefault(_new_order_name_key(name), cid)

    include = set(companies)
    unmatched = 0
    for n in _new_order_interest_names():
        cid = by_name.get(_new_order_name_key(n))
        if cid is None:
            unmatched += 1
        else:
            include.add(cid)
    if unmatched:
        logger.warning(f"new-order: {unmatched} interest option name(s) had no companies.json match")

    for cid, (_, cf) in by_id.items():
        if any(_new_order_has_value(cf.get(k)) for k in NEW_ORDER_ISSUER_FIELDS):
            include.add(cid)

    result = {}
    for cid in include:
        name = by_id[cid][0] if cid in by_id else companies.get(cid, "")
        if name:
            result[cid] = name
    result = _new_order_drop_restricted(result)

    if result:
        _new_order_cache.update(at=now, companies=dict(result))
    return result


def render_new_order_page(pid: int, first_name: str, token: str, sso_email: str = "") -> dict:
    companies = load_new_order_companies()

    company_options = "".join(
        f'<option value="{cid}">{html.escape(cname)}</option>'
        for cid, cname in sorted(companies.items(), key=lambda kv: kv[1].lower())
    )

    def structure_group(side_key, hint, lead=""):
        radios = "".join(
            f'<label style="font-weight:normal;display:block;"><input type="radio" name="structure" value="{val}" required> {html.escape(label)}<br>'
            f'<span style="display:inline-block;font-size:12px;color:#888;margin:2px 0 0 22px;">{html.escape(NEW_ORDER_STRUCTURE_DESCS[side_key][val])}</span></label>'
            for val, (label, _ids) in NEW_ORDER_STRUCTURES[side_key].items()
        )
        lead_html = f'<p style="font-size:13px;font-weight:bold;margin:6px 0 4px 0;">{lead}</p>' if lead else ""
        return (f'<div id="st-{side_key}">'
                f'<p class="st-hint" style="font-size:12px;color:#888;margin:6px 0 4px 0;">{hint}</p>{lead_html}'
                f'<div style="display:flex;flex-direction:column;gap:10px;margin-top:6px;">{radios}</div></div>')

    sso_hidden = f'<input type="hidden" name="new_email" value="{html.escape(sso_email)}">' if sso_email else ""
    body = f"""
    <h1>New Order</h1>
    <p class="subtitle">Hello{f" {html.escape(first_name)}" if first_name else ""}! Tell us what you'd like to buy or sell. You'll enter price and size on the next screen.</p>

    <form method="POST" id="new-order">
      <input type="hidden" name="new_person_id" value="{pid}">
      <input type="hidden" name="new_token" value="{html.escape(token)}">
      {sso_hidden}
      <input type="text" name="website" value="" style="position:absolute;left:-9999px;" tabindex="-1" autocomplete="off">

      <div class="field">
        <label>I want to</label>
        <div style="display:flex;gap:24px;margin-top:6px;">
          <label style="font-weight:normal;"><input type="radio" name="side" value="buy" required> Buy</label>
          <label style="font-weight:normal;"><input type="radio" name="side" value="sell" required> Sell</label>
        </div>
      </div>

      <div class="field" id="st-wrap">
        <label>Structure</label>
        {structure_group("sell", "If selling:", "Selling SPV units? Choose SPV / fund units even if the SPV is on the cap table.")}
        {structure_group("buy", "If buying:")}
      </div>

      <div class="field">
        <label>Company</label>
        <input type="text" id="co-search" placeholder="Type to search companies…" autocomplete="off" style="width:100%;padding:10px;font-size:15px;margin-bottom:8px;">
        <select name="company_id" required style="width:100%;padding:10px;font-size:15px;">
          <option value="">— Select a company —</option>
          {company_options}
          <option value="other">My company isn't listed</option>
        </select>
        <div id="co-other" style="margin-top:10px;">
          <label style="font-weight:normal;font-size:13px;">Company name (if not listed)</label>
          <input type="text" name="company_other" maxlength="120" autocomplete="off" style="width:100%;padding:10px;font-size:15px;">
        </div>
      </div>

      <div class="field" id="attest-wrap">
        <label id="attest-buy" style="font-weight:normal;display:block;margin-top:6px;"><input type="checkbox" name="attest_buy" value="1"> {html.escape(ATTEST_TEXT["buy"])}</label>
        <label id="attest-sell" style="font-weight:normal;display:block;margin-top:6px;"><input type="checkbox" name="attest_sell" value="1"> {html.escape(ATTEST_TEXT["sell"])}</label>
      </div>

      <div class="field" id="vis-wrap">
        {visibility_radios_html(VIS_ALL, "", company_span_id="vis-co")}
      </div>

      <div class="actions">
        <button type="submit" name="submit_action" value="create" class="btn-primary">Continue →</button>
      </div>
    </form>
    <p style="text-align:center;font-size:11px;color:#bbb;margin-top:16px;">
      Reference only. Not an offer to buy or sell securities.
    </p>
    <script>
    (function() {{
      var f = document.getElementById('new-order');
      f.querySelectorAll('.st-hint').forEach(function(h) {{ h.style.display = 'none'; }});
      function sync() {{
        var r = f.querySelector('input[name=side]:checked'), side = r ? r.value : '';
        document.getElementById('st-wrap').style.display = side ? '' : 'none';
        ['sell', 'buy'].forEach(function(k) {{
          var box = document.getElementById('st-' + k), show = (side === k);
          box.style.display = show ? '' : 'none';
          box.querySelectorAll('input').forEach(function(i) {{ i.disabled = !show; if (!show) i.checked = false; }});
        }});
        document.getElementById('attest-wrap').style.display = side ? '' : 'none';
        ['sell', 'buy'].forEach(function(k) {{
          var lab = document.getElementById('attest-' + k), cb = lab.querySelector('input'), show = (side === k);
          lab.style.display = show ? '' : 'none';
          cb.disabled = !show; cb.required = show;
          if (!show) cb.checked = false;
        }});
        var other = (f.company_id.value === 'other'), box = document.getElementById('co-other');
        box.style.display = other ? '' : 'none';
        box.querySelector('input').required = other;
        // Visibility: sell only; its company label follows the chosen company.
        var vis = document.getElementById('vis-wrap'), visOn = (side === 'sell');
        vis.style.display = visOn ? '' : 'none';
        vis.querySelectorAll('input').forEach(function(i) {{ i.disabled = !visOn; }});
        var coName = '';
        if (other) coName = box.querySelector('input').value.trim();
        else if (f.company_id.value && f.company_id.selectedIndex >= 0) coName = f.company_id.options[f.company_id.selectedIndex].text;
        document.getElementById('vis-co').textContent = coName || 'this company';
      }}
      f.addEventListener('change', sync);
      sync();
      // Company search: rebuild the select from the full list on each keystroke.
      var sel = f.company_id, q = document.getElementById('co-search');
      var all = Array.prototype.map.call(sel.options, function(o) {{ return [o.value, o.text]; }});
      q.addEventListener('input', function() {{
        var term = q.value.trim().toLowerCase(), cur = sel.value, cos = 0, last = '';
        while (sel.options.length) sel.remove(0);
        all.forEach(function(p) {{
          var keep = (p[0] === '' || p[0] === 'other');
          if (!keep && (!term || p[1].toLowerCase().indexOf(term) !== -1)) {{ keep = true; cos++; last = p[0]; }}
          if (keep) sel.add(new Option(p[1], p[0]));
        }});
        sel.value = (term && cos === 1) ? last : cur;
        if (sel.selectedIndex < 0) sel.value = '';
        sync();
      }});
    }})();
    </script>
    """
    return html_response(body)


def sign_in_page() -> dict:
    return html_response(f"""
    <h1>New Order</h1>
    <p class="subtitle" style="margin-top:12px">Sign in to add buy or sell orders, and to see full deal details, your portfolio and watchlist.</p>
    <div class="actions" style="margin-top:20px">
      <a href="{html.escape(cognito_url('login'))}" class="btn-primary" style="display:inline-block;text-decoration:none;text-align:center;">Sign in for full access</a>
    </div>
    <p style="text-align:center;font-size:13px;margin-top:14px;">
      <a href="{html.escape(cognito_url('signup'))}" style="color:#2563eb;text-decoration:none;">New here? Create an account</a>
    </p>
    """)


def unknown_signin_page(email: str) -> dict:
    """Signed in, but the email isn't in Pipeline: create nothing, tell Chad
    (once per address per UTC day so reloads don't spam)."""
    day = _utcnow().strftime("%Y-%m-%d")
    digest = hashlib.sha256(email.lower().encode()).hexdigest()[:32]
    first = True
    try:
        boto3.client("s3", region_name="us-east-1").put_object(
            Bucket=QA_BUCKET, Key=f"new-order-unknown/{day}/{digest}.lock",
            Body=email.lower().encode(), IfNoneMatch="*")
    except Exception as e:
        first = "PreconditionFailed" not in str(e)
    if first:
        send_email(
            CHAD_EMAIL,
            f"New order request from unknown sign-in: {email}",
            f"{email} is signed in (gg_id) and opened New Order, but no Pipeline person has that email.\n"
            f"Nothing was created. Set them up and follow up.",
            html=email_html(
                f'<p style="margin:0 0 12px 0;"><strong>{html.escape(email)}</strong> is signed in (gg_id) and opened '
                f'New Order, but no Pipeline person has that email.</p>'
                f'<p style="margin:0;font-size:13px;">Nothing was created. Set them up and follow up.</p>'
            ),
        )
    return html_response(
        '<h1>Thanks — we\'ll be in touch shortly</h1>'
        '<p class="subtitle" style="margin-top:12px">We\'ll confirm your account and follow up by email. '
        'In the meantime, explore what\'s trading now.</p>'
        '<div class="actions" style="margin-top:20px">'
        '<a href="https://trades.graciagroup.com/" class="btn-primary" '
        'style="display:inline-block;text-decoration:none;text-align:center;">Go to trades →</a></div>',
        head_extra='<meta http-equiv="refresh" content="5;url=https://trades.graciagroup.com/">'
    )


def account_setup_page(wait: int, email: str = "") -> dict:
    """No Pipeline person yet: refresh every ACCOUNT_WAIT_SECS carrying the
    try count. Sign-in rides on the gg_id cookie; nothing is emailed here."""
    resp = html_response(
        '<h1>Almost there</h1>'
        '<p class="subtitle" style="margin-top:12px">Your account is being set up — this usually takes a minute.</p>'
        f'<p class="subtitle" style="margin-top:12px">You\'re signed in as <strong>{html.escape(email or "")}</strong>. '
        'If that isn\'t the email we have on file for you at Rainmaker, please '
        '<a href="https://trades.graciagroup.com/?signout=1">sign out</a> and sign in with that one instead.</p>',
        head_extra=f'<meta http-equiv="refresh" content="{ACCOUNT_WAIT_SECS};url=?action=new&amp;wait={wait + 1}">')
    resp["headers"]["Cache-Control"] = "no-store"
    return resp


def new_order_for_email(email: str, wait: int = 0) -> dict:
    """New Order page for a verified sign-in email (sso or gg_id)."""
    if not FORM_HMAC_SECRET:
        logger.error("new-order: FORM_HMAC_SECRET unset; signed-in New Order disabled")
        return error_page("New orders are temporarily unavailable. Please reply to any of our emails and we'll set it up.")
    jwt = get_jwt()
    matches = find_people_by_email(email, jwt)
    if not matches:
        if wait < ACCOUNT_WAIT_TRIES:
            return account_setup_page(wait, email)
        return unknown_signin_page(email)
    person = pick_person(matches)
    return render_new_order_page(int(person["id"]), (person.get("first_name") or "").strip(),
                                 make_new_token(int(person["id"]), email), email.lower())


# ── GET handler ───────────────────────────────────────────────────────────────

def handle_get(params: dict, event: dict = None) -> dict:
    action = params.get("action", "")

    if action == "unsubscribe":
        person_id = params.get("person_id", "")
        token     = params.get("token", "")
        try:
            pid = int(person_id)
        except (ValueError, TypeError):
            return error_page("Invalid unsubscribe link.")
        # Unsubscribe also takes a legacy (HMAC_SECRET_OLD) token.
        if not (verify_token(pid, token) or is_legacy_token(pid, token)):
            return error_page("Invalid or expired link.")
        person_url = f"https://app.pipelinecrm.com/people/{pid}"
        send_email(
            AGENT_EMAIL,
            f"Unsubscribe request: person {pid}",
            f"Please set newsletter to Unsubscribed for person ID {pid}.\n{person_url}",
            html=email_html(
                f'<p style="margin:0 0 12px 0;">Please set newsletter to '
                f'<strong>Unsubscribed</strong> for person ID {pid}.</p>'
                f'<p style="margin:0;font-size:13px;">'
                f'<a href="{person_url}" style="{EMAIL_LINK_STYLE}">Open person {pid}</a></p>'
            )
        )
        return html_response("""
        <h1>Unsubscribed</h1>
        <p class="subtitle" style="margin-top:12px">
          You won't receive automated deal update reminders anymore.
        </p>
        """)

    if action == "new":
        person_id = params.get("person_id", "")
        token     = params.get("token", "")
        if person_id or token:
            # Emailed token link
            try:
                pid = int(person_id)
            except (ValueError, TypeError):
                return error_page("Invalid link.")
            if not verify_new_token(pid, token):
                return error_page(bad_link_msg(f"new:{pid}", token, "Invalid or expired link."))
            jwt = get_jwt()
            p_result = call_pipeline_api("GET", f"/people/{pid}.json", jwt=jwt)
            if p_result["status"] != 200 or not isinstance(p_result["data"], dict):
                return error_page("Contact not found.")
            first_name = (p_result["data"].get("first_name") or "").strip()
            return render_new_order_page(pid, first_name, make_new_token(pid))

        # No token: trades' sso handoff first, then the gg_id cookie.
        # A valid sso renders the page directly (no redirect, so it works even
        # if the cookie never comes back through CloudFront), sets gg_id for
        # later visits, and strips sso from the address bar client-side.
        try:
            wait = max(0, int(params.get("wait", "0")))
        except (ValueError, TypeError):
            wait = 0
        sso_email = verify_sso_handoff(params.get("sso", ""))
        if sso_email:
            resp = new_order_for_email(sso_email, wait)
            resp["cookies"] = resp.get("cookies", []) + [make_identity_cookie(sso_email)]
            resp["body"] = resp["body"].replace(
                "</body>",
                "<script>try{history.replaceState(null,'',location.pathname+'?action=new');}catch(e){}</script></body>", 1)
            return resp
        email = read_identity_email(event)
        if not email:
            return sign_in_page()
        return new_order_for_email(email, wait)

    deal_id_str = params.get("deal_id", "")
    token       = params.get("token", "")
    try:
        deal_id = int(deal_id_str)
    except (ValueError, TypeError):
        return error_page("Invalid deal link.")
    if not verify_deal_token(deal_id, token):
        return error_page(bad_link_msg(deal_id, token, "Invalid or expired link."))

    jwt    = get_jwt()
    result = call_pipeline_api("GET", f"/deals/{deal_id}.json", jwt=jwt)
    if result["status"] != 200:
        return error_page(f"Deal not found (ID {deal_id}).")
    deal = result["data"]

    # Fetch company data for valuation context
    company_id  = (deal.get("company") or {}).get("id")
    company_rec = {}
    if company_id:
        c_result = call_pipeline_api("GET", f"/companies/{company_id}.json", jwt=jwt)
        if c_result["status"] == 200:
            company_rec = c_result["data"]

    unsub_url, new_url = form_links(deal)
    return render_form(deal, company_rec, unsub_url, load_all_deals(), new_url,
                       structure_override=params.get("as", ""))


def load_all_deals() -> list:
    """Full deals snapshot from S3 for mirror-anchor computation ([] on failure)."""
    all_deals = []
    try:
        s3  = boto3.client("s3")
        obj = s3.get_object(Bucket="full-pipeline-cache", Key="deals.json")
        data = json.loads(obj["Body"].read())
        if isinstance(data, list):
            all_deals = data
        elif isinstance(data, dict):
            all_deals = data.get("deals") or []
    except Exception as e:
        logger.warning(f"Failed to load deals.json from S3: {e}")
    return all_deals


def form_links(deal: dict):
    contact_id = (deal.get("primary_contact") or {}).get("id", 0)
    unsub_url  = f"?action=unsubscribe&person_id={contact_id}&token={make_token(contact_id)}"
    new_url    = f"?action=new&person_id={contact_id}&token={make_new_token(contact_id)}" if contact_id else ""
    return unsub_url, new_url


# ── New Order create (POST) ──────────────────────────────────────────────────

def _new_order_repost_form(params: dict, side: str, overrides: dict, label: str, primary: bool = True) -> str:
    """One-button form that re-POSTs the original New Order fields with overrides."""
    keys = ["new_person_id", "new_token", "new_email", "side", "structure", f"attest_{side}",
            "company_id", "company_other", "confirm_other", "confirm_new", "visibility"]
    vals = {k: params.get(k, "") for k in keys}
    vals.update(overrides)
    hidden = "".join(f'<input type="hidden" name="{k}" value="{html.escape(str(v), quote=True)}">'
                     for k, v in vals.items() if str(v) != "")
    cls = "btn-primary" if primary else "btn-cancel"
    return (f'<form method="POST" style="margin:10px 0 0 0;">{hidden}'
            '<input type="text" name="website" value="" style="position:absolute;left:-9999px;" tabindex="-1" autocomplete="off">'
            f'<button type="submit" name="submit_action" value="create" class="{cls}" style="width:100%;">{html.escape(label)}</button></form>')


def did_you_mean_page(params: dict, side: str, typed: str, matches: list) -> dict:
    buttons = "".join(_new_order_repost_form(params, side, {"company_id": cid, "company_other": ""},
                                             f"Yes — {name}") for cid, name in matches)
    buttons += _new_order_repost_form(params, side, {"company_id": "other", "confirm_other": "1"},
                                      f"No — '{typed}' is a different company", primary=False)
    return html_response(
        '<h1>Did you mean&hellip;?</h1>'
        f'<p class="subtitle" style="margin-top:12px">We already list a company like &ldquo;{html.escape(typed)}&rdquo;. '
        'Please pick it so your order is linked to the right company.</p>' + buttons)


def open_order_page(params: dict, side: str, company_name: str, open_ids: list, picked_key: str) -> dict:
    """Interstitial: the person already has open order(s) for this company and side."""
    st_by_id = {}
    if picked_key:
        st_by_id = {d.get("id"): structure_key((d.get("custom_fields") or {}).get(STRUCTURE_FIELD))
                    for d in load_all_deals() if d.get("id") in open_ids}
    links = ""
    for i in open_ids:
        url = f"?deal_id={i}&token={make_deal_token(i)}"
        if picked_key and st_by_id.get(i) != picked_key:
            url += f"&as={picked_key}"
        links += (f'<p style="margin:10px 0 0 0;"><a href="{html.escape(url)}" class="btn-primary" '
                  f'style="display:block;text-decoration:none;text-align:center;">Update order #{i}</a></p>')
    return html_response(
        f'<h1>You already have an open {side} order for {html.escape(company_name)}.</h1>'
        '<p class="subtitle" style="margin-top:12px">Update your existing order instead of creating a new one.</p>'
        + links + _new_order_repost_form(params, side, {"confirm_new": "1"}, "No — this is a separate order", primary=False))


def handle_new_order_create(params: dict, event: dict = None) -> dict:
    # Honeypot: bots that fill the hidden field get a fake success, no write
    if params.get("website", "").strip():
        return success_page("Order received")
    try:
        new_pid = int(params.get("new_person_id", ""))
    except (ValueError, TypeError):
        return error_page("Invalid submission.")
    # Identity: the token binds the person (and, for sign-ins, the gg_id email).
    sso_email = params.get("new_email", "").strip().lower()
    if not verify_new_token(new_pid, params.get("new_token", ""), sso_email):
        return error_page(bad_link_msg(f"new:{new_pid}", params.get("new_token", ""),
                                       "Invalid or expired link."))
    arrival = f"Signed in on trades ({sso_email})" if sso_email else "Emailed token link"

    side = params.get("side", "").strip().lower()
    if side not in ("buy", "sell"):
        return error_page("Please choose Buy or Sell.")
    side_label = "Buy" if side == "buy" else "Sell"
    structure_opts = NEW_ORDER_STRUCTURES[side]
    structure_choice = structure_opts.get(params.get("structure", "").strip())
    if not structure_choice:
        names = " / ".join(label for label, _ in structure_opts.values())
        return error_page(f"Please choose a structure for your {side_label.lower()} order ({names}).")
    structure_label, structure_ids = structure_choice
    if params.get(f"attest_{side}", "") != "1":
        return error_page("Please tick the confirmation box to continue.")

    new_cid, other_name = None, ""
    if params.get("company_id", "").strip() == "other":
        other_name = " ".join(params.get("company_other", "").split())[:120]
        if not other_name:
            return error_page("Please type your company's name, or pick it from the list.")
        if params.get("confirm_other", "") != "1":
            matches = similar_companies(other_name, load_new_order_companies())
            if matches:
                return did_you_mean_page(params, side, other_name, matches)
        guard_co = "other-" + (re.sub(r"[^a-z0-9]+", "-", other_name.lower()).strip("-")[:60] or "unnamed")
    else:
        try:
            new_cid = int(params.get("company_id", ""))
        except (ValueError, TypeError):
            return error_page("Please choose a company.")
        guard_co = str(new_cid)

    # Double-submit guard: only a resubmit within 10 minutes is blocked.
    s3_lock = boto3.client("s3")
    lock_key = f"new-order-locks/{new_pid}-{guard_co}-{side}.json"
    lock_age = new_order_lock_age(s3_lock, lock_key)
    if lock_age is not None and lock_age < NEW_ORDER_GUARD_SECS:
        return html_response(
            '<h1>Already received</h1>'
            '<p class="subtitle" style="margin-top:12px">We just received this order. '
            'If you would like to change it, just reply to any of our emails and we will '
            'send you an update link.</p>'
        )

    jwt_new = get_jwt()
    p_result = call_pipeline_api("GET", f"/people/{new_pid}.json", jwt=jwt_new)
    if p_result["status"] != 200 or not isinstance(p_result["data"], dict):
        return error_page("Contact not found.")
    new_person = p_result["data"]
    new_owner_id = new_person.get("owner_id")

    if new_cid:
        c_result = call_pipeline_api("GET", f"/companies/{new_cid}.json", jwt=jwt_new)
        if c_result["status"] != 200 or not isinstance(c_result["data"], dict):
            return error_page("Company not found.")
        new_company_name = (c_result["data"].get("name") or "").strip() or "Unknown"
    else:
        new_company_name = other_name   # never create a Pipeline company

    new_type_id = BUY_TYPE_ID if side == "buy" else SELL_TYPE_ID
    existing_open = open_orders_for(new_pid, new_cid, new_type_id) if new_cid else []
    if existing_open and params.get("confirm_new", "") != "1":
        picked_key = structure_key(structure_ids) if side == "sell" else ""
        return open_order_page(params, side, new_company_name, existing_open, picked_key)
    new_deal_name = f"{new_company_name}: {side_label}"
    anthropic_hold = is_anthropic_sell(side == "sell", new_company_name, new_deal_name, bool(new_cid))
    new_stage_label = "Hold" if anthropic_hold else "Inquiry"

    deal_body = {
        "name": new_deal_name,
        "primary_contact_id": new_pid,
        "deal_stage_id": HOLD_STAGE_ID if anthropic_hold else INQUIRY_STAGE_ID,
        "revenue_type_id": REVENUE_TYPE_COMMISSION_ID,
        "custom_fields": {DEAL_TYPE_FIELD: [new_type_id], STRUCTURE_FIELD: structure_ids,
                          NEXUS_FIELD: NEXUS_DIRECT_ID, CP_DIRECT_FIELD: CP_DIRECT_YES_ID,
                          LAST_CONFIRMED_FIELD: confirmed_today()},
    }
    new_vis = normalize_visibility(params.get("visibility", "")) if side == "sell" else None
    if new_vis is not None:
        deal_body["custom_fields"][VISIBILITY_FIELD] = new_vis
    if new_cid:
        deal_body["company_id"] = new_cid
    if new_owner_id:
        deal_body["user_id"] = new_owner_id

    create_result = call_pipeline_api("POST", "/deals.json", {"deal": deal_body}, jwt=jwt_new)
    if create_result["status"] in (400, 422):
        # Validation rejection (nothing created): never let the last-confirmed stamp block the order.
        logger.error(f"last-confirmed: create with {LAST_CONFIRMED_FIELD} rejected: "
                     f"{create_result['status']} {str(create_result['data'])[:300]}; retrying without it")
        deal_body["custom_fields"].pop(LAST_CONFIRMED_FIELD, None)
        create_result = call_pipeline_api("POST", "/deals.json", {"deal": deal_body}, jwt=jwt_new)
    created = create_result.get("data") if isinstance(create_result.get("data"), dict) else {}
    if create_result["status"] not in (200, 201) or not created.get("id"):
        logger.error(f"new-order create failed: {create_result}")
        return error_page("Sorry — we could not create your order. Please reply to our email and we will set it up for you.")
    new_deal_id = created["id"]
    nexus_ok = ensure_nexus_cp_direct(new_deal_id, created, jwt_new)
    publish_fresh_deal(new_deal_id, jwt_new)
    if new_vis is not None:
        write_visibility_override(new_deal_id, new_vis)

    try:
        s3_lock.put_object(
            Bucket=QA_BUCKET, Key=lock_key,
            Body=json.dumps({"deal_id": new_deal_id, "created_at": _utcnow().isoformat()}).encode(),
        )
    except Exception as e:
        logger.warning(f"new-order lock write failed: {e}")

    # Attestation record: append-only (never overwrites an existing key).
    attested_at = _utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    attest_saved = True
    try:
        s3_lock.put_object(
            Bucket=QA_BUCKET, Key=f"attestations/{new_deal_id}.json", IfNoneMatch="*",
            ContentType="application/json",
            Body=json.dumps({
                "deal_id": new_deal_id,
                "person_id": new_pid,
                "email": sso_email or (new_person.get("email") or "").strip(),
                "side": side,
                "text": ATTEST_TEXT[side],
                "attested_at": attested_at,
                "source_ip": ((event or {}).get("requestContext") or {}).get("http", {}).get("sourceIp", ""),
            }).encode(),
        )
    except Exception as e:
        attest_saved = False
        logger.error(f"new-order: attestation record write failed for deal {new_deal_id}: {e}")

    # Chad's notification
    new_person_name = _person_name(new_person) or f"Person {new_pid}"
    new_person_email = (new_person.get("email") or "").strip() or "—"
    new_deal_url = f"https://app.pipelinecrm.com/deals/{new_deal_id}"
    company_line = new_company_name if new_cid else f"{other_name} (not linked)"
    facts = [
        ("Side", side_label),
        ("Structure", structure_label),
        ("Company", company_line),
        ("Person", f"{new_person_name} — {new_person_email}"),
        ("Arrived via", arrival),
    ]
    if new_vis is not None:
        facts.append(("Visibility", VIS_LABELS[new_vis]))
    facts.append(("Deal", f"#{new_deal_id} ({new_stage_label}): {new_deal_url}"))
    alerts, notes = [], [f"Attestation checked {attested_at}"]
    if nexus_ok:
        notes.insert(0, NEXUS_OK_LINE)
    else:
        alerts.append(NEXUS_FAIL_LINE)
    if not attest_saved:
        alerts.append(f"Attestation record NOT saved to s3://{QA_BUCKET}/attestations/{new_deal_id}.json")
    if anthropic_hold:
        alerts.append(ANTHROPIC_SELL_LINE)
    if not new_cid:
        alerts.append(f"Company not linked — link '{other_name}' in Pipeline")
    if existing_open:
        alerts.append("Note: they already have open order(s) "
                      + ", ".join(f"#{i}" for i in existing_open) + " for this company/side")
    if sso_email:
        try:
            sso_matches = find_people_by_email(sso_email, jwt_new)
        except Exception as e:
            logger.warning(f"new-order: match listing failed: {e}")
            sso_matches = []
        if len(sso_matches) > 1:
            notes.append(f"{sso_email} matches {len(sso_matches)} Pipeline people (used #{new_pid}): " + "; ".join(
                f"#{m.get('id')} {_person_name(m) or '—'}"
                + (" [Whitelist]" if WHITELIST_TAG_ID in _tag_ids(m) else "")
                + f" updated {m.get('updated_at') or '—'}"
                for m in sso_matches))

    text_body = "\n".join(
        [f"New {side_label} order via the New Order form."]
        + [f"{k}: {v}" for k, v in facts]
        + ([""] + alerts if alerts else []) + ([""] + notes if notes else [])
    )
    rows_html = "".join(
        f'<tr><td style="padding:4px 12px 4px 0;color:#6b7280;font-size:13px;white-space:nowrap;vertical-align:top;">{k}</td>'
        f'<td style="padding:4px 0;font-size:13px;">{html.escape(v)}</td></tr>'
        for k, v in facts[:-1]
    ) + (f'<tr><td style="padding:4px 12px 4px 0;color:#6b7280;font-size:13px;">Deal</td>'
         f'<td style="padding:4px 0;font-size:13px;"><a href="{new_deal_url}" style="{EMAIL_LINK_STYLE}">#{new_deal_id}</a> ({new_stage_label})</td></tr>')
    send_email(
        CHAD_EMAIL,
        f"New {side_label} order via form: {new_company_name} ({new_person_name})",
        text_body,
        html=email_html(
            f'<p style="margin:0 0 12px 0;">New <strong>{side_label}</strong> order via the New Order form.</p>'
            f'<table style="border-collapse:collapse;margin-bottom:8px;">{rows_html}</table>'
            + "".join(f'<p style="margin:12px 0 0 0;font-size:13px;color:#b91c1c;font-weight:600;">{html.escape(a)}</p>' for a in alerts)
            + "".join(f'<p style="margin:12px 0 0 0;font-size:13px;color:#4b5563;">{html.escape(n)}</p>' for n in notes)
        ),
    )

    return {
        "statusCode": 302,
        "headers": {"Location": f"?deal_id={new_deal_id}&token={make_deal_token(new_deal_id)}"},
        "body": "",
    }


# ── POST handler ──────────────────────────────────────────────────────────────

def handle_post(body_str: str, qs: dict = None, event: dict = None) -> dict:
    params = {}
    for part in body_str.split("&"):
        if "=" in part:
            k, v = part.split("=", 1)
            params[urllib.parse.unquote_plus(k)] = urllib.parse.unquote_plus(v)

    if qs:
        for k, v in qs.items():
            if k not in params:
                params[k] = v

    logger.info(f"POST parsed fields: {list(params.keys())}")

    if params.get("signup") == "weekly":
        return handle_weekly_signup(params)

    if params.get("qa") == "submit":
        return handle_qa_submit(params)

    if params.get("qa") == "answer":
        return handle_qa_answer_submit(params)

    if params.get("submit_action") == "create" and params.get("new_person_id"):
        return handle_new_order_create(params, event)

    deal_id_str   = params.get("deal_id", "")
    submit_action = params.get("submit_action", "confirm")

    try:
        deal_id = int(deal_id_str)
    except (ValueError, TypeError):
        return error_page("Invalid submission.")

    # Every deal write below (hold, the default confirm/update save, still
    # active, cancel) needs the signed deal-link token -- deal IDs are public.
    # It rides in the form's query string and in a hidden field.
    if not verify_deal_token(deal_id, params.get("token", "")):
        return error_page(bad_link_msg(deal_id, params.get("token", ""), "Invalid or expired link."))

    jwt = get_jwt()

    if submit_action == "hold":
        deal_url = f"https://app.pipelinecrm.com/deals/{deal_id}"
        result = put_deal_confirmed(deal_id, {"deal_stage_id": 2094373}, jwt)
        if result["status"] != 200:
            return error_page("Could not put the deal on hold. Please try again or contact us.")
        publish_fresh_deal(deal_id, jwt)
        send_email(
            CHAD_EMAIL,
            f"Deal put on HOLD via update form: deal {deal_id}",
            f"The client clicked PUT ON HOLD — deal {deal_id} stage set to Hold.\n"
            f"Pipeline: {deal_url}",
            html=email_html(
                f'<p style="margin:0 0 12px 0;">The client clicked '
                f'<strong>PUT ON HOLD</strong> — deal {deal_id} stage set to '
                f'<strong>Hold</strong>.</p>'
                f'<p style="margin:0;font-size:13px;">'
                f'<a href="{deal_url}" style="{EMAIL_LINK_STYLE}">Open deal {deal_id}</a></p>'
            )
        )
        return success_page("Deal put on hold")

    if submit_action == "still_active":
        # "Still active — no changes": POST only (handle_post), signed link
        # token required; writes only LAST_CONFIRMED_FIELD = today.
        if not verify_deal_token(deal_id, params.get("token", "")):
            return error_page(bad_link_msg(deal_id, params.get("token", ""), "Invalid or expired link."))
        result = call_pipeline_api("PUT", f"/deals/{deal_id}.json",
                                   {"deal": {"custom_fields": {LAST_CONFIRMED_FIELD: confirmed_today()}}}, jwt=jwt)
        write_ok = result["status"] == 200
        if write_ok:
            publish_fresh_deal(deal_id, jwt)
        else:
            logger.error(f"last-confirmed: still-active PUT failed for deal {deal_id}: "
                         f"{result['status']} {str(result['data'])[:300]}")
        data = result["data"] if isinstance(result["data"], dict) else {}
        deal_name = ((data.get("deal") if isinstance(data.get("deal"), dict) else data).get("name") or "").strip()
        if not deal_name:
            got = call_pipeline_api("GET", f"/deals/{deal_id}.json", jwt=jwt)
            if got["status"] == 200 and isinstance(got["data"], dict):
                deal_name = (got["data"].get("name") or "").strip()
        deal_label = deal_name or f"Deal #{deal_id}"
        line = f"{deal_label} confirmed active by client"
        if not write_ok:
            line += f" (Pipeline write FAILED, HTTP {result['status']})"
        try:
            send_email(CHAD_EMAIL, line, line, html=email_html(f'<p style="margin:0;">{html.escape(line)}</p>'))
        except Exception as e:
            logger.error(f"Still-active email failed for deal {deal_id}: {e}")
        return success_page("Thanks — your order is confirmed as active.",
                            subtitle="No changes were made to your order.")

    if submit_action == "cancel":
        # Cancel really cancels: PUT the stage to Obsolete first; only on
        # success email Chad. Requires the signed link token (it rides in
        # the form's own query string) since this write is destructive.
        if not verify_deal_token(deal_id, params.get("token", "")):
            return error_page(bad_link_msg(deal_id, params.get("token", ""), "Invalid or expired link."))
        deal_url = f"https://app.pipelinecrm.com/deals/{deal_id}"
        result = call_pipeline_api("PUT", f"/deals/{deal_id}.json",
                                   {"deal": {"deal_stage_id": OBSOLETE_STAGE_ID}}, jwt=jwt)
        if result["status"] != 200:
            logger.error(f"Cancel PUT failed for deal {deal_id}: {result['status']} {str(result['data'])[:300]}")
            return error_page(f"Could not cancel the deal (Pipeline error {result['status']}). "
                              "Nothing was changed. Please try again or contact us.")
        publish_fresh_deal(deal_id, jwt)
        data = result["data"] if isinstance(result["data"], dict) else {}
        deal_name = ((data.get("deal") if isinstance(data.get("deal"), dict) else data).get("name") or "").strip()
        if not deal_name:
            got = call_pipeline_api("GET", f"/deals/{deal_id}.json", jwt=jwt)
            if got["status"] == 200 and isinstance(got["data"], dict):
                deal_name = (got["data"].get("name") or "").strip()
        deal_label = f"{deal_name} (#{deal_id})" if deal_name else f"#{deal_id}"
        try:
            send_email(
                CHAD_EMAIL,
                f"Deal cancelled via update form: {deal_label}",
                f"Deal {deal_label} was cancelled via the update form and set to Obsolete.\n"
                f"Pipeline: {deal_url}",
                html=email_html(
                    f'<p style="margin:0 0 12px 0;">Deal <strong>{html.escape(deal_label)}</strong> was '
                    f'cancelled via the update form and set to <strong>Obsolete</strong>.</p>'
                    f'<p style="margin:0;font-size:13px;">'
                    f'<a href="{deal_url}" style="{EMAIL_LINK_STYLE}">Open deal {deal_id}</a></p>'
                )
            )
        except Exception as e:
            logger.error(f"Cancel email failed for deal {deal_id} (stage already set to Obsolete): {e}")
        return success_page("Deal removed.",
                            subtitle="It&rsquo;s now archived; use Reopen on your dashboard to bring it back.")

    # Fetch current deal for old vs new comparison
    current_result = call_pipeline_api("GET", f"/deals/{deal_id}.json", jwt=jwt)
    current_deal   = current_result["data"] if current_result["status"] == 200 else {}
    current_cf     = current_deal.get("custom_fields", {})
    contact_name   = (current_deal.get("primary_contact") or {}).get("full_name", "client")
    company        = (current_deal.get("company") or {}).get("name", "")
    old_stage      = (current_deal.get("deal_stage") or {}).get("name", "—")

    company_id  = (current_deal.get("company") or {}).get("id")
    company_rec = {}
    if company_id:
        c_result = call_pipeline_api("GET", f"/companies/{company_id}.json", jwt=jwt)
        if c_result["status"] == 200:
            company_rec = c_result["data"]

    # Extract submitted fields
    def _f(v):
        if v in (None, ""): return None
        try: return float(str(v).replace(",", "."))
        except (ValueError, TypeError): return None

    gross_val    = params.get("gross", "").strip()
    net_val      = params.get("net", "").strip()
    share_val    = params.get("share_count", "").strip().replace(",", "")
    share_class_val = params.get("share_class", "").strip()
    min_val      = params.get("min_size", "").strip().replace(",", "").replace("$", "").replace(" ", "")
    max_val      = params.get("max_size", "").strip().replace(",", "").replace("$", "").replace(" ", "")
    mgmt_fee_val = params.get("mgmt_fee", "").strip()
    carry_val    = params.get("carry", "").strip()
    layers_val   = params.get("layers", "").strip()
    fund_exempt_val = params.get("fund_exemption", "").strip()
    seller_fee_val = params.get("seller_fee", "").strip()
    est_val_raw  = params.get("est_valuation", "").strip()
    comments     = params.get("comments", "").strip()

    sell       = is_sell(current_cf)

    # Side lock: sellers only ever set net, buyers only ever set gross.
    if sell and gross_val:
        logger.warning(f"Deal {deal_id}: ignoring posted gross={gross_val!r} on a sell deal")
        gross_val = ""
    if not sell and net_val:
        logger.warning(f"Deal {deal_id}: ignoring posted net={net_val!r} on a buy deal")
        net_val = ""

    # Sell net change: stored gross is now stale, so clear it (0 clears in
    # Pipeline; null doesn't). Unchanged or absent net leaves gross untouched.
    gross_clear = False
    if sell and net_val:
        try: new_net_f = float(net_val)
        except ValueError: new_net_f = None
        stored_net = _f(parse_cf(current_cf, NET_FIELD))
        # Only a non-zero stored gross needs clearing; none/0 means nothing is written.
        if (new_net_f is not None and (stored_net is None or abs(new_net_f - stored_net) > 0.0001)
                and _f(parse_cf(current_cf, GROSS_FIELD))):
            gross_clear = True

    eff_net    = _f(net_val)   or _f(parse_cf(current_cf, NET_FIELD))
    eff_gross  = _f(gross_val) or _f(parse_cf(current_cf, GROSS_FIELD))
    eff_shares = _f(share_val) or _f(parse_cf(current_cf, SHARE_COUNT_FIELD))
    structure  = parse_cf(current_cf, STRUCTURE_FIELD)

    # Seller-chosen structure (sell deals only): replaces the stored one for
    # every downstream decision and is written in the same PUT.
    old_structure_key = structure_key(current_cf.get(STRUCTURE_FIELD))
    structure_override = valid_structure_override(params.get("structure_override", "")) if sell else ""
    if structure_override == old_structure_key:
        structure_override = ""
    if structure_override:
        structure = [STRUCTURE_KEY_IDS[structure_override]]

    # Transaction size check (confirm only): sizes are total dollars, never a
    # per-share price. Rejects before any Pipeline write; entries are kept.
    if submit_action == "confirm" and (min_val or max_val):
        size_err = None
        sizes = {}
        for _k, _v in (("min", min_val), ("max", max_val)):
            if not _v:
                continue
            try:
                _n = float(_v)
            except ValueError:
                _n = None
            if _n is None or _n != _n or _n in (float("inf"), float("-inf")):
                size_err = SIZE_PER_SHARE_MSG
                break
            if _n < MIN_TRANSACTION_SIZE:
                size_err = MIN_SIZE_MSG
                break
            sizes[_k] = _n
        if not size_err:
            _price_raw = net_val if sell else gross_val
            try:
                _price = float(_price_raw) if _price_raw else None
            except ValueError:
                _price = None
            if _price is not None and any(abs(_n - _price) < 0.0001 for _n in sizes.values()):
                size_err = SIZE_PER_SHARE_MSG
            elif "min" in sizes and "max" in sizes and sizes["min"] > sizes["max"]:
                size_err = SIZE_ORDER_MSG
        if size_err:
            logger.info(f"Deal {deal_id}: transaction size rule failed; nothing written")
            unsub_url, new_url = form_links(current_deal)
            resp = render_form(current_deal, company_rec, unsub_url, load_all_deals(), new_url,
                               form_error=size_err, posted=params, structure_override=structure_override)
            resp["statusCode"] = 400
            return resp

    # Deadline check (sell confirm only): never save a date that has already
    # passed. Rejects before any Pipeline write; entries are kept.
    if submit_action == "confirm" and sell and deadline_is_past(params.get("deadline", "")):
        logger.info(f"Deal {deal_id}: past deadline posted; nothing written")
        unsub_url, new_url = form_links(current_deal)
        resp = render_form(current_deal, company_rec, unsub_url, load_all_deals(), new_url,
                           form_error=DEADLINE_PAST_MSG, posted=params, structure_override=structure_override)
        resp["statusCode"] = 400
        return resp

    # SPV detection (mirrors render_form logic)
    submit_is_spv = False
    if structure is not None:
        try:
            submit_is_spv = int(float(str(structure))) == 5077906
        except (ValueError, TypeError):
            if isinstance(structure, list):
                submit_is_spv = 5077906 in [int(x) for x in structure if x]

    # SPV sell orders don't collect share count: never write or clear it.
    if submit_is_spv and sell and share_val:
        logger.warning(f"Deal {deal_id}: ignoring posted share_count={share_val!r} on an SPV sell deal")
        share_val = ""
        eff_shares = _f(parse_cf(current_cf, SHARE_COUNT_FIELD))

    # SPV sell orders: valuation rules by Seller Role (mirrors the form's JS).
    est_val_num = parse_valuation(est_val_raw) if (submit_is_spv and sell) else None
    est_val_unknown = False
    if submit_is_spv and sell:
        _posted_role = params.get("seller_role", "").strip()
        role_eff = seller_role_id(_posted_role) if _posted_role else seller_role_id(parse_cf(current_cf, SELLER_ROLE_FIELD))
        is_gp = role_eff == SR_NEW_ALLOCATION_ID
        val_hidden = (not is_gp) and (_f(net_val) or 0) > 0 and last_round_basis(company_rec) is not None
        est_val_unknown = (not is_gp) and not est_val_raw and params.get("est_val_unknown", "") == "1"
        if submit_action == "confirm":
            val_err = None
            if est_val_raw and est_val_num is None and not val_hidden:
                val_err = valuation_input_error(est_val_raw) or EST_VAL_SMALL_MSG
            elif is_gp and est_val_num is None:
                val_err = ROUND_VAL_MSG
            elif not is_gp and not net_val and est_val_num is None:
                val_err = PRICE_OR_VAL_MSG
            elif not is_gp and not val_hidden and est_val_num is None and not est_val_unknown:
                val_err = VAL_OR_UNKNOWN_MSG
            if val_err:
                logger.info(f"Deal {deal_id}: SPV sell valuation rule failed ({val_err}); nothing written")
                unsub_url, new_url = form_links(current_deal)
                resp = render_form(current_deal, company_rec, unsub_url, load_all_deals(), new_url,
                                   form_error=val_err, posted=params, structure_override=structure_override)
                resp["statusCode"] = 400
                return resp
        if est_val_raw and est_val_num is None:
            comments = f"Est. valuation (as typed): {est_val_raw}" + (f" | {comments}" if comments else "")

    # Sell-side: estimate gross from net by commission tier, for every
    # structure. Tier basis: submitted max, else stored max, else shares × net.
    # In memory only: Chad sets sell gross in Pipeline by hand, never the form.
    commission_rate = None
    est_gross_sell  = None
    if sell and eff_net:
        tier_basis = _f(max_val) or _f(parse_cf(current_cf, MAX_SIZE_FIELD))
        if not tier_basis and eff_shares:
            tier_basis = eff_shares * eff_net
        commission_rate = commission_rate_for_size(tier_basis)
        est_gross_sell = round(eff_net * (1 + commission_rate), 4)
    # Gross used for stage and Max Size derivation (estimate on sells).
    # A gross being cleared never counts on its own.
    if est_gross_sell is not None:
        calc_gross = est_gross_sell
    else:
        calc_gross = None if gross_clear else eff_gross

    has_shares    = bool(eff_shares)
    has_price     = bool(eff_net) or bool(calc_gross)
    has_structure = bool(structure)
    if submit_is_spv and sell:
        # SPV sells: price OR valuation, plus max size and structure; share count not required.
        has_val  = est_val_num is not None or bool(est_val_dollars(parse_cf(current_cf, EST_VAL_FIELD)))
        has_max  = bool(_f(max_val) or _f(parse_cf(current_cf, MAX_SIZE_FIELD)))
        is_firm  = (has_price or has_val) and has_max and has_structure
    else:
        is_firm  = has_shares and has_price and has_structure
    new_stage      = FIRM_STAGE_ID if is_firm else INQUIRY_STAGE_ID
    new_stage_name = "Firm" if new_stage == FIRM_STAGE_ID else "Inquiry"
    anthropic_hold = is_anthropic_sell(sell, company, current_deal.get("name", ""), bool(company_id))
    if anthropic_hold:
        new_stage, new_stage_name = HOLD_STAGE_ID, "Hold"

    # Build Pipeline update payload
    custom = {REFRESH_FIELD: 60}
    # Visibility: sell deals only, and only when the form posted the control
    # (an old cached page without it leaves the field untouched).
    new_vis = normalize_visibility(params.get("visibility", "")) if (sell and "visibility" in params) else None
    if new_vis is not None:
        custom[VISIBILITY_FIELD] = new_vis
    if structure_override:
        custom[STRUCTURE_FIELD] = [STRUCTURE_KEY_IDS[structure_override]]
    if net_val:
        try: custom[NET_FIELD] = float(net_val)
        except ValueError: pass
    if gross_val:
        try: custom[GROSS_FIELD] = float(gross_val)
        except ValueError: pass
    if gross_clear:
        custom[GROSS_FIELD] = 0
    if share_val:
        try: custom[SHARE_COUNT_FIELD] = float(share_val)
        except ValueError: pass
    if share_class_val:
        try: custom[SHARE_CLASS_FIELD] = int(share_class_val)
        except ValueError: pass
    if min_val:
        try: custom[MIN_SIZE_FIELD] = float(min_val)
        except ValueError: pass
    data_room_val = params.get("data_room", "").strip().lower()
    if data_room_val == "yes":
        custom[DATA_ROOM_FIELD] = DATA_ROOM_YES_ID
    elif data_room_val == "no":
        custom[DATA_ROOM_FIELD] = DATA_ROOM_NO_ID
    if mgmt_fee_val:
        try: custom[MGMT_FEE_FIELD] = float(mgmt_fee_val)
        except ValueError: pass
    if carry_val:
        try: custom[CARRY_FIELD] = float(carry_val)
        except ValueError: pass
    if layers_val:
        try: custom[LAYERS_FIELD] = int(layers_val)
        except ValueError: pass
    if fund_exempt_val:
        try: custom[FUND_EXEMPT_FIELD] = int(fund_exempt_val)
        except ValueError: pass
    seller_role_val = params.get("seller_role", "").strip()
    if seller_role_val:
        try: custom[SELLER_ROLE_FIELD] = int(seller_role_val)
        except ValueError: pass
    deadline_form_val = params.get("deadline", "").strip()
    if deadline_form_val:
        custom[DEADLINE_FIELD] = deadline_form_val
    if seller_fee_val:
        try: custom[SELLER_FEE_FIELD] = float(seller_fee_val)
        except ValueError: pass
    if est_val_num is not None and est_val_num > 0:
        custom[EST_VAL_FIELD] = round(est_val_num / 1e9, 6)  # billions
    elif est_val_unknown:
        custom[EST_VAL_FIELD] = 0.0  # Unknown is stored as an explicit 0
    series_val = params.get("series", "").strip()
    if submit_is_spv and sell and share_class_val == str(PREFERRED_CLASS_ID) and series_val:
        try: custom[SERIES_FIELD] = int(series_val)
        except ValueError: pass

    # Max size: use the entered value if provided, otherwise derive shares x gross.
    if max_val:
        try: custom[MAX_SIZE_FIELD] = float(max_val)
        except ValueError:
            if eff_shares and calc_gross:
                custom[MAX_SIZE_FIELD] = round(eff_shares * calc_gross, 2)
    elif eff_shares and calc_gross:
        custom[MAX_SIZE_FIELD] = round(eff_shares * calc_gross, 2)

    result  = put_deal_confirmed(deal_id, {"deal_stage_id": new_stage, "custom_fields": custom}, jwt)
    logger.info(f"Pipeline update: {result['status']}")

    if result["status"] != 200:
        logger.error(f"Pipeline update failed: {result}")
        fail_text = (
            f"Client submitted an update but Pipeline write failed.\n"
            f"HTTP {result['status']}: {result['data']}\n\n"
            f"Submitted: net={net_val or '—'} gross={gross_val or '—'} "
            f"shares={share_val or '—'} min={min_val or '—'}\n"
            f"Comments: {comments or '—'}\n"
            f"Pipeline: https://app.pipelinecrm.com/deals/{deal_id}"
        )
        deal_url = f"https://app.pipelinecrm.com/deals/{deal_id}"
        fail_html = email_html(
            '<p style="margin:0 0 12px 0;color:#b91c1c;font-weight:600;">'
            'Client submitted an update but Pipeline write failed.</p>'
            f'<p style="margin:0 0 8px 0;font-size:13px;">'
            f'<strong>HTTP {result["status"]}:</strong> {result["data"]}</p>'
            '<p style="margin:0 0 4px 0;font-size:13px;color:#4b5563;">Submitted:</p>'
            f'<ul style="margin:0 0 12px 18px;padding:0;font-size:13px;color:#4b5563;">'
            f'<li>net: {net_val or "—"}</li>'
            f'<li>gross: {gross_val or "—"}</li>'
            f'<li>shares: {share_val or "—"}</li>'
            f'<li>min: {min_val or "—"}</li>'
            f'<li>comments: {comments or "—"}</li>'
            f'</ul>'
            f'<p style="margin:0;font-size:13px;">'
            f'<a href="{deal_url}" style="{EMAIL_LINK_STYLE}">Open deal {deal_id}</a></p>'
        )
        send_email(
            CHAD_EMAIL,
            f"⚠ Deal update failed — deal {deal_id}",
            fail_text,
            html=fail_html,
        )
        return error_page("We couldn't save your update right now. Chad has been notified.")
    publish_fresh_deal(deal_id, jwt)
    if new_vis is not None:
        write_visibility_override(deal_id, new_vis)
    # Sell deals always show Visibility in Chad's email; without the posted control
    # (old cached page) show the stored Pipeline value, blank = All investors.
    if sell:
        shown_vis = new_vis if new_vis is not None else normalize_visibility(parse_cf(current_cf, VISIBILITY_FIELD))
        vis_line = f"Visibility: {VIS_LABELS[shown_vis]}"
    else:
        vis_line = ""

    # Confirm the stale sell gross actually cleared; never blocks the seller.
    # Pipeline returns the cleared value as the string "0.0".
    gross_clear_failed = False
    gross_clear_unverified = False
    if gross_clear:
        chk = call_pipeline_api("GET", f"/deals/{deal_id}.json", jwt=jwt)
        chk_cf = chk["data"].get("custom_fields") if chk["status"] == 200 and isinstance(chk["data"], dict) else None
        if not isinstance(chk_cf, dict):
            gross_clear_unverified = True
            logger.warning(f"Deal {deal_id}: gross clear unverified (GET {chk['status']})")
        else:
            chk_gross = parse_cf(chk_cf, GROSS_FIELD)
            if _f(chk_gross):
                gross_clear_failed = True
                logger.error(f"Deal {deal_id}: gross clear not confirmed (gross={chk_gross!r})")

    contact_id = (current_deal.get("primary_contact") or {}).get("id", 0)
    contact_email = ""
    person = {}
    if contact_id:
        p = call_pipeline_api("GET", f"/people/{contact_id}.json", jwt=jwt)
        if p["status"] == 200:
            person = p["data"]
            contact_email = person.get("email") or ""
            live_name = (person.get("full_name") or "").strip()
            if not live_name:
                first = (person.get("first_name") or "").strip()
                last  = (person.get("last_name") or "").strip()
                live_name = f"{first} {last}".strip()
            if live_name:
                contact_name = live_name

    def fmt_email(val):
        if val is None or val == "":
            return "—"
        try:
            f = float(str(val).replace(",", "."))
            if f == int(f):
                return f"${int(f):,}"
            return f"${f:,.2f}"
        except Exception:
            return str(val)

    def fmt_px(val):
        # Net/gross: a stored 0 (or "0.0") means no price.
        return "—" if _f(val) == 0 else fmt_email(val)

    def fmt_count(val):
        if val is None or val == "":
            return "—"
        try:
            f = float(str(val).replace(",", "."))
            if f == int(f):
                return f"{int(f):,}"
            return f"{f:,.2f}"
        except Exception:
            return str(val)

    def fmt_size_short(val):
        # Round to nearest $50K below $1M, nearest $500K at/above $1M.
        if val is None or val == "":
            return "—"
        try:
            n = float(str(val).replace(",", ""))
        except (ValueError, TypeError):
            return "—"
        if n < 1_000_000:
            rounded_k = int((n + 25_000) // 50_000) * 50
        else:
            rounded_k = int((n + 250_000) // 500_000) * 500
        if rounded_k >= 1000:
            millions = rounded_k / 1000
            if millions == int(millions):
                return f"${int(millions)}M"
            return f"${millions:.1f}M"
        return f"${rounded_k}K"

    def fmt_pct(val):
        if val is None or val == "":
            return "—"
        try:
            f = float(str(val).replace(",", "."))
            return f"{int(f)}%" if f == int(f) else f"{f:g}%"
        except Exception:
            return str(val)

    side = "Sell" if is_sell(current_cf) else "Buy"
    deal_name = current_deal.get("name", f"{side} Order: {company}")
    header_company = email_header_company(company, current_deal.get("name", ""), deal_id)

    # Net and Gross "after" reflect what we actually wrote (or kept) to the CRM
    current_net   = parse_cf(current_cf, NET_FIELD)
    current_gross = parse_cf(current_cf, GROSS_FIELD)
    new_net       = custom.get(NET_FIELD)
    new_gross     = custom.get(GROSS_FIELD)
    net_after     = new_net   if new_net   is not None else current_net
    gross_after   = new_gross if new_gross is not None else current_gross
    gross_after_disp = "— (cleared)" if gross_clear else fmt_px(gross_after)

    # Market row from company Hiive Bid/Ask (sell → bid, buy → ask)
    sell_deal     = is_sell(current_cf)
    ccf           = company_rec.get("custom_fields", {}) if company_rec else {}
    hiive_field   = HIIVE_BID_FIELD if sell_deal else HIIVE_ASK_FIELD
    hiive_val_raw = parse_cf(ccf, hiive_field)
    if hiive_val_raw in (None, ""):
        market_value = "— (no market data)"
    else:
        market_value = fmt_email(hiive_val_raw)

    new_max    = custom.get(MAX_SIZE_FIELD)
    new_shares = custom.get(SHARE_COUNT_FIELD)
    new_layers = custom.get(LAYERS_FIELD)

    _LAYER_LABELS = {7000228: "SPV on cap table", 7000229: "2-Layer SPV", 7000230: "3-Layer SPV"}
    def fmt_layers(val):
        if val in (None, ""):
            return "—"
        try:
            return _LAYER_LABELS.get(int(float(str(val))), str(val))
        except (ValueError, TypeError):
            return str(val)

    _FE_LABELS = {7200027: "3(c)(1)", 7200028: "3(c)(7)", 7201486: "Other / Non-US"}
    new_fe = custom.get(FUND_EXEMPT_FIELD)
    def fmt_fe(val):
        if val in (None, ""):
            return "—"
        try:
            return _FE_LABELS.get(int(float(str(val))), str(val))
        except (ValueError, TypeError):
            return str(val)

    # Header size: prefer derived max, else current Max Size; rounded to nearest
    # $50K below $1M, nearest $500K at/above $1M.
    max_after_raw = new_max if new_max is not None else parse_cf(current_cf, MAX_SIZE_FIELD)
    size_display = fmt_size_short(max_after_raw)

    # Premium / discount vs market (Hiive Price)
    hiive_price_field = HIIVE_PRICE_FIELD
    hiive_px_raw = parse_cf(ccf, hiive_price_field)
    mkt_premium_str = "—"
    if hiive_px_raw not in (None, ""):
        try:
            hiive_px_f = float(str(hiive_px_raw).replace(",", "."))
            compare_src = None if gross_clear else gross_after
            compare_price = float(str(compare_src).replace("$", "").replace(",", "")) if compare_src not in ("—", None, "") else None
            est_tag = ""
            if sell_deal and not compare_price and est_gross_sell:
                compare_price, est_tag = est_gross_sell, " (est.)"
            if compare_price and hiive_px_f:
                pct = ((compare_price - hiive_px_f) / hiive_px_f) * 100
                if pct >= 0:
                    mkt_premium_str = f'<span style="color:#16a34a">+{pct:.1f}% premium{est_tag}</span>'
                else:
                    mkt_premium_str = f'<span style="color:#dc2626">{pct:.1f}% discount{est_tag}</span>'
        except (ValueError, TypeError):
            pass

    rows = [
        ("Net price",   fmt_px(current_net),      fmt_px(net_after)),
        ("vs Market",   "",                       mkt_premium_str),
        ("Gross price", fmt_px(current_gross),    gross_after_disp),
        ("Shares",      fmt_count(parse_cf(current_cf, SHARE_COUNT_FIELD)), fmt_count(new_shares if new_shares is not None else parse_cf(current_cf, SHARE_COUNT_FIELD))),
        ("Size",
         f"{fmt_email(parse_cf(current_cf, MIN_SIZE_FIELD))} – {fmt_email(parse_cf(current_cf, MAX_SIZE_FIELD))}",
         f"{fmt_email(min_val or parse_cf(current_cf, MIN_SIZE_FIELD))} – {fmt_email(new_max if new_max is not None else parse_cf(current_cf, MAX_SIZE_FIELD))}"),
    ]
    if submit_is_spv:
        if sell:
            _ev_old = fmt_est_val_display(parse_cf(current_cf, EST_VAL_FIELD))
            _ev_new = fmt_est_val_display(custom[EST_VAL_FIELD]) if EST_VAL_FIELD in custom else _ev_old
            _sr_after = custom.get(SELLER_ROLE_FIELD, parse_cf(current_cf, SELLER_ROLE_FIELD))
            rows.append((est_val_label(_sr_after), _ev_old, _ev_new))
            _SER_LABELS = dict(SERIES_OPTS)
            def fmt_series(val):
                if val in (None, ""):
                    return "—"
                try:
                    return _SER_LABELS.get(int(float(str(val))), str(val))
                except (ValueError, TypeError):
                    return str(val)
            _ser_old = parse_cf(current_cf, SERIES_FIELD)
            _ser_new = custom.get(SERIES_FIELD)
            rows.append(("Series", fmt_series(_ser_old), fmt_series(_ser_new if _ser_new is not None else _ser_old)))
        rows += [
            ("Upfront fee", fmt_pct(parse_cf(current_cf, SELLER_FEE_FIELD)),  fmt_pct(seller_fee_val or parse_cf(current_cf, SELLER_FEE_FIELD))),
            ("Mgmt fee",    fmt_pct(parse_cf(current_cf, MGMT_FEE_FIELD)),    fmt_pct(mgmt_fee_val or parse_cf(current_cf, MGMT_FEE_FIELD))),
            ("Carry",       fmt_pct(parse_cf(current_cf, CARRY_FIELD)),       fmt_pct(carry_val or parse_cf(current_cf, CARRY_FIELD))),
            ("Layers",      fmt_layers(parse_cf(current_cf, LAYERS_FIELD)),   fmt_layers(new_layers if new_layers is not None else parse_cf(current_cf, LAYERS_FIELD))),
            ("Fund Exemption", fmt_fe(parse_cf(current_cf, FUND_EXEMPT_FIELD)), fmt_fe(new_fe if new_fe is not None else parse_cf(current_cf, FUND_EXEMPT_FIELD))),
        ]
        _SR_LABELS = {7020357: "GP — syndicating new allocation", 7000232: "GP — facilitating LP sale", 7000231: "GP — selling own units", 7205050: "GP — selling entire SPV", 7000233: "LP — GP consent obtained", 7000234: "LP — GP consent needed", 7000235: "LP — platform holder"}
        def fmt_sr(val):
            if val in (None, ""):
                return "—"
            try:
                return _SR_LABELS.get(int(float(str(val))), str(val))
            except (ValueError, TypeError):
                return str(val)
        def fmt_dl(val):
            return str(val)[:10].replace("/", "-") if val not in (None, "") else "—"
        new_sr = custom.get(SELLER_ROLE_FIELD)
        new_dl = custom.get(DEADLINE_FIELD)
        if sell:
            rows.append(("Seller Role", fmt_sr(parse_cf(current_cf, SELLER_ROLE_FIELD)), fmt_sr(new_sr if new_sr is not None else parse_cf(current_cf, SELLER_ROLE_FIELD))))
            rows.append(("Deadline", fmt_dl(parse_cf(current_cf, DEADLINE_FIELD)), fmt_dl(new_dl if new_dl is not None else parse_cf(current_cf, DEADLINE_FIELD))))
    structure_change_line = ""
    if structure_override:
        _st_old = STRUCTURE_KEY_LABELS.get(old_structure_key, "—")
        _st_new = STRUCTURE_KEY_LABELS[structure_override]
        rows.append(("Structure", _st_old, _st_new))
        structure_change_line = f"Seller changed structure: {_st_old} → {_st_new} — please review"
    structure_mismatch_line = ""
    if sell and (structure_override or old_structure_key) == "direct":
        _mm = STRUCTURE_MISMATCH_RE.search(comments)
        if _mm:
            structure_mismatch_line = (f"Possible structure mismatch: marked Direct but the seller's text mentions "
                                       f"'{_mm.group(0)}' — please check.")
    rows.append(("Stage", old_stage, new_stage_name))

    # Plain-text fallback (preserve existing line-based format)
    col1 = max(len(r[0]) for r in rows)
    col2 = max(len(r[1]) for r in rows)

    header = f"{'Field':<{col1}}  {'Before':<{col2}}  After"
    divider = "─" * (col1 + col2 + 20)
    table_lines = [header, divider]
    for label, old_v, new_v in rows:
        changed = " ✓" if (label not in ("vs Market",) and old_v != new_v) else ""
        table_lines.append(f"{label:<{col1}}  {old_v:<{col2}}  {new_v}{changed}")

    header_text = f'{header_company}: {size_display} {"Sell" if sell_deal else "Buy"}'
    email_lines = [
        deal_name if company else header_text,
        f"{contact_name} — {contact_email or '—'}",
        f"Deal: https://app.pipelinecrm.com/deals/{deal_id}",
        f"Lead: https://app.pipelinecrm.com/people/{contact_id}",
        "",
        *table_lines,
    ]
    if commission_rate is not None and eff_net:
        email_lines.append(f"(gross = net × {1 + commission_rate:g} ({commission_rate * 100:g}% tier) = ${est_gross_sell:,.2f}/share est.)")
    if gross_clear_failed:
        email_lines += ["", GROSS_CLEAR_FAIL_MSG]
    elif gross_clear_unverified:
        email_lines += ["", GROSS_CLEAR_UNVERIFIED_MSG]
    if structure_change_line:
        email_lines += ["", structure_change_line]
    if structure_mismatch_line:
        email_lines += ["", structure_mismatch_line]
    if anthropic_hold:
        email_lines += ["", ANTHROPIC_SELL_LINE]
    if vis_line:
        email_lines += ["", vis_line]
    if comments:
        email_lines += ["", f"Client note (may need a public-notes update): {comments}"]
    email_lines += ["", "Refresh reset to 60 days."]

    # HTML body
    th_style = (
        "text-align:left;font-size:12px;font-weight:600;color:#6b7280;"
        "padding:8px 10px;background:#f9fafb;border-bottom:1px solid #e5e7eb;"
    )
    td_style = "font-size:13px;padding:10px;border-bottom:1px solid #f3f4f6;"
    body_rows_html = []
    for label, old_v, new_v in rows:
        is_market = (label == "vs Market")
        changed = (not is_market) and (old_v != new_v)
        tr_open = '<tr style="background:#fafafa;">' if is_market else "<tr>"
        check = ' <span style="color:#16a34a;">✓</span>' if changed else ""
        body_rows_html.append(
            f'{tr_open}'
            f'<td style="{td_style}">{label}</td>'
            f'<td style="{td_style}">{old_v}</td>'
            f'<td style="{td_style}">{new_v}{check}</td>'
            f'</tr>'
        )

    table_html = (
        '<table style="width:100%;border-collapse:collapse;table-layout:fixed;margin-bottom:16px;">'
        '<thead><tr>'
        f'<th style="{th_style}">Field</th>'
        f'<th style="{th_style}">Before</th>'
        f'<th style="{th_style}">After</th>'
        '</tr></thead>'
        f'<tbody>{"".join(body_rows_html)}</tbody>'
        '</table>'
    )

    header_html = (
        '<h2 style="font-size:18px;font-weight:600;color:#111827;'
        'margin:0 0 6px 0;padding-bottom:6px;border-bottom:1px solid #e5e7eb;">'
        f'{html.escape(header_text)}'
        '</h2>'
    )

    contact_email_html = (
        f'<a href="mailto:{contact_email}" style="{EMAIL_LINK_STYLE}">{contact_email}</a>'
        if contact_email else "—"
    )
    contact_line_html = (
        f'<p style="margin:0 0 4px 0;color:#4b5563;font-size:13px;">'
        f'{contact_name} — {contact_email_html}</p>'
    )

    links_html = (
        '<p style="margin:0 0 16px 0;font-size:13px;">'
        f'<a href="https://app.pipelinecrm.com/deals/{deal_id}" style="{EMAIL_LINK_STYLE}">Deal</a>'
        ' &nbsp;·&nbsp; '
        f'<a href="https://app.pipelinecrm.com/people/{contact_id}" style="{EMAIL_LINK_STYLE}">Lead</a>'
        '</p>'
    )

    comments_html = ""
    if gross_clear_failed:
        comments_html += (
            '<p style="margin:16px 0 0 0;font-size:13px;color:#b91c1c;font-weight:600;">'
            f'{GROSS_CLEAR_FAIL_MSG}</p>'
        )
    elif gross_clear_unverified:
        comments_html += (
            '<p style="margin:16px 0 0 0;font-size:13px;color:#b91c1c;font-weight:600;">'
            f'{GROSS_CLEAR_UNVERIFIED_MSG}</p>'
        )
    if structure_change_line:
        comments_html += (
            '<p style="margin:16px 0 0 0;font-size:13px;color:#b45309;font-weight:600;">'
            f'{html.escape(structure_change_line)}</p>'
        )
    if structure_mismatch_line:
        comments_html += (
            '<p style="margin:16px 0 0 0;font-size:13px;color:#b45309;font-weight:600;">'
            f'{html.escape(structure_mismatch_line)}</p>'
        )
    if anthropic_hold:
        comments_html += (
            '<p style="margin:16px 0 0 0;font-size:13px;color:#b91c1c;font-weight:600;">'
            f'{ANTHROPIC_SELL_LINE}</p>'
        )
    if vis_line:
        comments_html += (
            '<p style="margin:16px 0 0 0;font-size:13px;color:#b45309;font-weight:600;">'
            f'{html.escape(vis_line)}</p>'
        )
    if comments:
        comments_html += (
            '<p style="margin:16px 0 0 0;font-size:13px;color:#4b5563;">'
            '<span style="font-weight:600;color:#1f2937;">Client note:</span> '
            f'{comments}</p>'
        )

    footer_html = (
        '<p style="margin:16px 0 0 0;color:#4b5563;font-size:13px;">'
        'Refresh reset to 60 days.</p>'
    )

    inner_html = header_html + contact_line_html + links_html + table_html + comments_html + footer_html

    send_email(
        CHAD_EMAIL,
        f"{deal_name} — {contact_name} (#{deal_id})",
        "\n".join(email_lines),
        html=email_html(inner_html),
    )

    dest = seller_landing_url(deal_id, contact_email.strip(), person if isinstance(person, dict) else {}) if sell else None
    return success_page("Update received!", subtitle=ANTHROPIC_SELL_MSG if anthropic_hold else None, dest=dest)


def handle_weekly_signup(params: dict) -> dict:
    """Anonymous visitor on a public deal page asked to join the weekly trades list.
    No CRM write — just email Chad for manual review. Honeypot + one-per-day dedup."""
    # Honeypot: bots that fill the hidden field get a fake success, no email
    if params.get("website", "").strip():
        return _weekly_signup_success(params.get("deal_id", ""))

    email = (params.get("signup_email", "") or "").strip()
    if "@" not in email or len(email) > 254:
        return error_page("Please enter a valid email address.")

    deal_id   = (params.get("deal_id", "") or "").strip()
    deal_name = (params.get("deal_name", "") or "").strip()

    # One email per address per UTC day: atomic S3 lock stops double-clicks and
    # repeat-POST bots from flooding the inbox.
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    digest = hashlib.sha256(email.lower().encode()).hexdigest()
    lock_key = f"weekly-signups/{day}/{digest}.lock"
    s3 = boto3.client("s3", region_name="us-east-1")
    try:
        s3.put_object(Bucket=QA_BUCKET, Key=lock_key, Body=email.lower().encode(), IfNoneMatch="*")
    except s3.exceptions.ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in ("PreconditionFailed", "412") or status == 412:
            return _weekly_signup_success(deal_id)
        raise

    safe_email = html.escape(email)
    safe_deal  = html.escape(deal_name) if deal_name else html.escape(deal_id)
    send_email(
        CHAD_EMAIL,
        f"New weekly-list signup: {email}",
        f"Email: {email}\nSource deal: {deal_name} (id {deal_id})\nPage: https://trades.graciagroup.com/deal/{deal_id}\n\nManually add to Pipeline / weekly mailer list if legitimate.",
        html=email_html(
            f"<p><strong>New weekly trades list signup</strong></p>"
            f"<p>Email: <a href='mailto:{safe_email}' style='{EMAIL_LINK_STYLE}'>{safe_email}</a><br>"
            f"Source deal: {safe_deal} (id {html.escape(deal_id)})<br>"
            f"Page: <a href='https://trades.graciagroup.com/deal/{html.escape(deal_id)}' style='{EMAIL_LINK_STYLE}'>deal page</a></p>"
            f"<p>Manually add to Pipeline / weekly mailer list if legitimate.</p>"
        ),
    )
    return _weekly_signup_success(deal_id)


def _weekly_signup_success(deal_id: str) -> dict:
    back_url = f"https://trades.graciagroup.com/deal/{deal_id}" if deal_id else TRADES_URL
    body = f"""
    <div class="success-icon">✓</div>
    <h1 style="text-align:center">You're on the list</h1>
    <p class="subtitle" style="text-align:center;margin-top:8px">The next weekly trades email goes out Monday. Returning you to the deal…</p>
    <script>setTimeout(function() {{ window.location.href = '{back_url}'; }}, 2500);</script>
    """
    return html_response(body)


def _record_gp_alloc(record, deal_id):
    """GP-allocation flag for a Q&A record; legacy records fall back to a deal fetch."""
    if "gp_allocation" in record:
        return bool(record["gp_allocation"])
    try:
        jwt = get_jwt()
        d = call_pipeline_api("GET", f"/deals/{deal_id}.json", jwt=jwt).get("data", {})
        cf = d.get("custom_fields", {}) or {}
        return seller_role_id(parse_cf(cf, SELLER_ROLE_FIELD)) == SR_NEW_ALLOCATION_ID
    except Exception as e:
        logger.error(f"QA gp_allocation lookup failed for {deal_id}: {e}")
        return False


def _record_answerer_role(record, deal_id):
    """Answerer role for a Q&A record; legacy records without a stored role infer it from the deal side."""
    answerer_role = record.get("answerer_role")
    if answerer_role not in ("buyer", "seller"):
        try:
            _jwt = get_jwt()
            _d = call_pipeline_api("GET", f"/deals/{deal_id}.json", jwt=_jwt).get("data", {})
            answerer_role = "seller" if is_sell(_d.get("custom_fields", {}) or {}) else "buyer"
        except Exception as _e:
            logger.error(f"QA answer role inference failed for {deal_id}: {_e}")
            answerer_role = "seller"
    return answerer_role


QA_CLASS_IDS = {"Common": 5077831, "Preferred": PREFERRED_CLASS_ID, "Both": 5077912}
QA_FE_IDS    = {"3(c)(1)": 7200027, "3(c)(7)": 7200028, "Other": 7201486}
QA_FIELD_NAMES = {
    MAX_SIZE_FIELD: "Max size", MIN_SIZE_FIELD: "Min size", EST_VAL_FIELD: "Est. valuation",
    DEADLINE_FIELD: "Deadline", SHARE_CLASS_FIELD: "Share class", SHARE_COUNT_FIELD: "Shares",
    SELLER_FEE_FIELD: "Seller fee", DATA_ROOM_FIELD: "Data room", FUND_EXEMPT_FIELD: "Fund exemption",
}


def qa_answers_to_custom(answers):
    """Seller Q&A answers -> (Pipeline custom_fields, [(qid, raw answer) not written]).
    Same parsing as the update-form submit; blank answers are ignored, unparseable
    ones are returned as skipped. Never maps fee_structure / accept_bid / prices."""
    custom, skipped = {}, []

    def _pos(raw):
        try:
            v = float(raw.replace("$", "").replace(",", ""))
        except ValueError:
            return None
        return v if v > 0 else None

    for qid, ad in answers.items():
        raw = (ad.get("answer") or "").strip() if isinstance(ad, dict) else ""
        if not raw:
            continue
        field, val = None, None
        if qid in ("max_ticket", "min_ticket", "shares_avail"):
            field = {"max_ticket": MAX_SIZE_FIELD, "min_ticket": MIN_SIZE_FIELD,
                     "shares_avail": SHARE_COUNT_FIELD}[qid]
            val = _pos(raw)
            if qid != "shares_avail" and val is not None and val < MIN_TRANSACTION_SIZE:
                val = None
        elif qid == "est_valuation":
            field = EST_VAL_FIELD
            num = parse_qa_valuation_billions(raw)
            val = round(num, 6) if num is not None else None
        elif qid == "deadline":
            field = DEADLINE_FIELD
            try:
                datetime.strptime(raw, "%Y-%m-%d")
                val = raw
            except ValueError:
                val = None
        elif qid == "class":
            field, val = SHARE_CLASS_FIELD, QA_CLASS_IDS.get(raw)
        elif qid == "seller_fee":
            field = SELLER_FEE_FIELD
            try:
                val = float(raw.replace("%", "").strip())
            except ValueError:
                val = None
        elif qid == "data_room_avail":
            field = DATA_ROOM_FIELD
            val = {"Yes": DATA_ROOM_YES_ID, "No": DATA_ROOM_NO_ID}.get(raw)
        elif qid == "fund_exemption":
            if raw == "Don't know":
                continue
            field, val = FUND_EXEMPT_FIELD, QA_FE_IDS.get(raw)
        else:
            continue
        if val is None:
            skipped.append((qid, raw))
        else:
            custom[field] = val
    return custom, skipped


def parse_qa_valuation_billions(raw):
    """Q&A est. valuation answer -> billions, or None. "2.5" / "$2.5B" -> 2.5,
    "150M" -> 0.15, "150,000,000" -> 0.15; bare 1,000-999,999 is ambiguous -> None.
    Must be at least $1M (0.001)."""
    if raw in (None, ""):
        return None
    s = str(raw).strip().lower().replace("$", "").replace(",", "").replace(" ", "")
    m = re.fullmatch(r"(\d+(?:\.\d*)?|\.\d+)([bm]?)", s)
    if not m:
        return None
    n = float(m.group(1))
    if m.group(2) == "b":
        val = n
    elif m.group(2) == "m":
        val = n / 1000
    elif n < 1000:
        val = n
    elif n >= 1_000_000:
        val = n / 1e9
    else:
        return None
    return val if val >= 0.001 else None


def _qa_num(raw):
    try:
        return float(str(raw).replace("$", "").replace(",", "").replace("%", "").strip())
    except (ValueError, TypeError):
        return None


def _qa_pct(v):
    return f"{int(v)}%" if v == int(v) else f"{v:g}%"


def fmt_qa_date(raw):
    """'2026-10-13' (or a stored ISO timestamp) -> 'Oct 13, 2026'; else None."""
    s = str(raw or "").strip()
    if not re.match(r"\d{4}-\d{2}-\d{2}($|T| )", s):
        return None
    try:
        d = datetime.strptime(s[:10], "%Y-%m-%d")
    except ValueError:
        return None
    return f"{d:%b} {d.day}, {d.year}"


def qa_dollar_in_text(raw):
    """Counter-text amount: '500000' / '$500000' -> '$500,000'; non-numeric kept, '$'-prefixed."""
    out = fmt_dollars_answer(str(raw).strip().lstrip("$"))
    return out if str(out).startswith("$") else f"${out}"


def qa_display_answer(qid, raw):
    """Display text for a seller Q&A answer (emails, note, record copy). Display only."""
    if raw in (None, ""):
        return raw
    if qid == "est_valuation":
        bn = parse_qa_valuation_billions(raw)
        return fmt_est_val_display(round(bn, 6)) if bn is not None else raw
    if QA_ANSWER.get(qid, {}).get("type") == "dollars":
        return fmt_dollars_answer(raw)
    if qid == "seller_fee":
        v = _qa_num(raw)
        return _qa_pct(v) if v is not None else raw
    if qid == "deadline":
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(raw).strip()):
            return fmt_qa_date(raw) or raw
        return raw
    if qid == "shares_avail":
        v = _qa_num(raw)
        if v is None:
            return raw
        return (f"{int(v):,}" if v == int(v) else f"{v:,.2f}") + " shares"
    return raw


def qa_field_display(field, val):
    """Display a Pipeline value for the Q&A 'Fields updated' list."""
    if val in (None, ""):
        return "—"
    if field == EST_VAL_FIELD:
        return fmt_est_val_display(val)
    if field in (MAX_SIZE_FIELD, MIN_SIZE_FIELD):
        return fmt_dollars_answer(val)
    if field == SHARE_COUNT_FIELD:
        return fmt(val)
    if field == SELLER_FEE_FIELD:
        v = _qa_num(val)
        return _qa_pct(v) if v is not None else str(val)
    if field == DEADLINE_FIELD:
        return fmt_qa_date(val) or str(val)
    labels = {
        SHARE_CLASS_FIELD: {5077831: "Common", 5077834: "Preferred", 5077912: "Mixed", 5077915: "Any"},
        DATA_ROOM_FIELD:   {DATA_ROOM_YES_ID: "Yes", DATA_ROOM_NO_ID: "No"},
        FUND_EXEMPT_FIELD: {7200027: "3(c)(1)", 7200028: "3(c)(7)", 7201486: "Other / Non-US"},
    }.get(field)
    if labels:
        try:
            return labels.get(int(float(str(val))), str(val))
        except (ValueError, TypeError):
            return str(val)
    return str(val)


def still_active_recently_sent(s3, deal_id) -> bool:
    """True if a still_active question went out for deal_id within STILL_ACTIVE_THROTTLE_DAYS
    (s3://QA_BUCKET/still-active/<deal_id>.json). Missing/unreadable record -> False."""
    try:
        obj = s3.get_object(Bucket=QA_BUCKET, Key=f"still-active/{deal_id}.json")
        sent_at = datetime.fromisoformat(json.loads(obj["Body"].read().decode())["sent_at"])
    except Exception as e:
        if "NoSuchKey" not in str(e):
            logger.error(f"still-active: throttle read failed for {deal_id}: {e}")
        return False
    if sent_at.tzinfo is None:
        sent_at = sent_at.replace(tzinfo=timezone.utc)
    return _utcnow() - sent_at < timedelta(days=STILL_ACTIVE_THROTTLE_DAYS)


def record_still_active_sent(s3, deal_id):
    try:
        s3.put_object(Bucket=QA_BUCKET, Key=f"still-active/{deal_id}.json",
                      Body=json.dumps({"sent_at": _utcnow().isoformat()}).encode(),
                      ContentType="application/json")
    except Exception as e:
        logger.error(f"still-active: throttle write failed for {deal_id}: {e}")


STILL_ACTIVE_THROTTLE_MSG = ("We've already asked about this order recently. "
                             "You'll hear from us as soon as they reply.")


def handle_qa_submit(params: dict) -> dict:
    """Buyer submitted a batch of questions from the public deal page. Stores the set
    in S3 keyed by an opaque set_id (so the buyer's email never rides in the seller's
    link) and emails the seller a magic link to answer."""
    try:
        deal_id = int(params.get("deal_id", ""))
    except (ValueError, TypeError):
        return error_page("Invalid submission.")

    buyer_email = (params.get("buyer_email", "") or "").strip()
    buyer_name  = (params.get("buyer_name", "") or "").strip()
    if "@" not in buyer_email:
        return error_page("Please enter a valid email so we can send you the answers.")

    selected = [k[2:] for k in params if k.startswith("q_")]
    if not selected:
        return error_page("Please select at least one question.")

    bid_amount = (params.get("bid_amount", "") or "").strip()
    bid_size   = (params.get("bid_size", "") or "").strip()
    # The buyer proposes a fee structure on the deal page; carry it through to the
    # seller's answer page, the same way bid_amount/bid_size are carried.
    fee_onetime = (params.get("fee_onetime", "") or "").strip()
    fee_man     = (params.get("fee_man", "") or "").strip()
    fee_carry   = (params.get("fee_carry", "") or "").strip()

    # Send-once guard: identical (deal, buyer, question set) submissions take an atomic
    # S3 lock via conditional write. A double-click loses the race and short-circuits.
    digest = hashlib.sha256(
        f"{deal_id}|{buyer_email.strip().lower()}|{','.join(sorted(selected))}".encode()
    ).hexdigest()
    lock_key = f"questions-sent/{deal_id}/{digest}.lock"
    s3 = boto3.client("s3", region_name="us-east-1")
    try:
        s3.put_object(Bucket=QA_BUCKET, Key=lock_key, Body=b"", IfNoneMatch="*")
    except s3.exceptions.ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in ("PreconditionFailed", "412") or status == 412:
            return success_page("Your questions have been sent to the counterparty.")
        raise

    jwt = get_jwt()
    deal = call_pipeline_api("GET", f"/deals/{deal_id}.json", jwt=jwt)
    deal_data = deal.get("data", {}) if isinstance(deal, dict) else {}
    deal_name = deal_data.get("name", f"Deal {deal_id}")
    contact_id = (deal_data.get("primary_contact") or {}).get("id", 0)

    cf            = deal_data.get("custom_fields", {}) or {}
    sell_deal     = is_sell(cf)
    asker_role    = "buyer"  if sell_deal else "seller"
    answerer_role = "seller" if sell_deal else "buyer"
    gp_alloc      = seller_role_id(parse_cf(cf, SELLER_ROLE_FIELD)) == SR_NEW_ALLOCATION_ID

    # still_active throttle: one ask per deal per STILL_ACTIVE_THROTTLE_DAYS. Drop it from
    # this send; other questions still go out.
    still_active_suppressed = False
    if "still_active" in selected and still_active_recently_sent(s3, deal_id):
        selected = [q for q in selected if q != "still_active"]
        still_active_suppressed = True
        try:
            _line = f"{deal_name}: repeat still-active request suppressed"
            send_email(CHAD_EMAIL, _line, _line)
        except Exception as e:
            logger.error(f"still-active: Chad suppression notice failed for {deal_id}: {e}")
        if not selected:
            return success_page(STILL_ACTIVE_THROTTLE_MSG)

    seller_email = ""
    seller_first = ""
    seller_full  = ""
    if contact_id:
        p = call_pipeline_api("GET", f"/people/{contact_id}.json", jwt=jwt)
        person = p.get("data", {}) if isinstance(p, dict) else {}
        seller_email = (person.get("email") or "").strip()
        seller_first = (person.get("first_name") or "").strip()
        seller_last  = (person.get("last_name") or "").strip()
        seller_full  = (person.get("full_name") or f"{seller_first} {seller_last}").strip()

    set_id = base64.urlsafe_b64encode(os.urandom(12)).decode().rstrip("=")
    record = {
        "set_id": set_id, "deal_id": deal_id, "deal_name": deal_name,
        "buyer_email": buyer_email, "buyer_name": buyer_name,
        "question_ids": selected, "bid_amount": bid_amount, "bid_size": bid_size,
        "fee_onetime": fee_onetime, "fee_man": fee_man, "fee_carry": fee_carry,
        "seller_email": seller_email, "status": "pending",
        "answerer_role": answerer_role, "asker_role": asker_role,
        "gp_allocation": gp_alloc,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        s3.put_object(
            Bucket=QA_BUCKET, Key=f"{deal_id}/{set_id}.json",
            Body=json.dumps(record).encode(), ContentType="application/json",
        )

        q_block = "\n".join(qa_email_q_line(q, bid_amount, bid_size, sell_deal, gp_alloc, answerer_role)
                             for q in selected)

        answer_link = f"{QA_SELF_URL}?qa=answer&deal_id={deal_id}&set={set_id}&token={make_token(set_id)}"

        if seller_email:
            hello = f"Hi {seller_first}," if seller_first else "Hi,"
            send_email(
                seller_email,
                f"A prospective {asker_role} is interested in {deal_name} — quick questions",
                f"{hello}\n\nA prospective {asker_role} is interested in {deal_name} and asked:\n\n"
                f"{q_block}\n\nYou can answer in a few taps here:\n{answer_link}\n\n— Gracia Group",
            )

        asker_name    = buyer_name or buyer_email
        answerer_name = seller_full or seller_email or "—"
        attribution   = f"{asker_role.title()} {asker_name} ({buyer_email}) asks {answerer_role.title()} {answerer_name}:"
        seller_note   = "" if seller_email else "\n(Counterparty has NO EMAIL ON FILE — handle manually.)\n"

        send_email(
            CHAD_EMAIL,
            f"Buyer Q&A: {deal_name} (#{deal_id})",
            f"New buyer Q&A on {deal_name} (deal {deal_id}).\n\n"
            f"{attribution}{seller_note}\n"
            f"{q_block}\n\n"
            f"Counterparty answer link: {answer_link}\n"
            f"Pipeline: https://app.pipelinecrm.com/deals/{deal_id}",
        )
    except Exception:
        try:
            s3.delete_object(Bucket=QA_BUCKET, Key=lock_key)
        except Exception as del_e:
            logger.error(f"Failed to release send-once lock {lock_key}: {del_e}")
        raise

    if "still_active" in selected and seller_email:
        record_still_active_sent(s3, deal_id)
    if still_active_suppressed:
        return success_page("Your questions have been sent to the counterparty.", STILL_ACTIVE_THROTTLE_MSG)
    return success_page("Your questions have been sent to the counterparty.")


def handle_qa_answer_submit(params: dict) -> dict:
    """Seller submitted answers. Appends public answers to the deal SUMMARY, emails the
    buyer (public) and Chad (full, incl. Gracia-only notes) as rich HTML, marks answered,
    ignores repeat submits."""
    deal_id = params.get("deal_id", "")
    set_id  = params.get("set", "")
    token   = params.get("token", "")

    if not (deal_id and set_id and token) or not verify_token(set_id, token):
        return error_page(bad_link_msg(set_id, token, "This link is invalid or has expired."))

    s3 = boto3.client("s3", region_name="us-east-1")
    try:
        obj = s3.get_object(Bucket=QA_BUCKET, Key=f"{deal_id}/{set_id}.json")
        record = json.loads(obj["Body"].read().decode())
    except Exception:
        return error_page("This request could not be found.")

    if record.get("status") == "answered":
        return success_page("You've already answered these questions — thank you.")

    deal_name    = record.get("deal_name", f"Deal {deal_id}")
    buyer_email  = record.get("buyer_email", "")
    buyer_name   = record.get("buyer_name", "")
    seller_email = record.get("seller_email", "")

    # Opt-out: counterparty does not want question requests. Set Messaging=Disallow,
    # do NOT notify the buyer, consume the link, notify Chad.
    if (params.get("optout") or "").strip() == "1":
        try:
            jwt = get_jwt()
            _res = call_pipeline_api("PUT", f"/deals/{deal_id}.json",
                                     {"deal": {"custom_fields": {"custom_label_4001285": 7187011}}}, jwt=jwt)
            if 200 <= (_res.get("status") or 0) < 300:
                publish_fresh_deal(deal_id, jwt)
        except Exception as e:
            logger.error(f"opt-out: failed to set Messaging=Disallow for {deal_id}: {e}")
        record["status"] = "answered"
        record["opted_out"] = True
        record["answered_at"] = datetime.now(timezone.utc).isoformat()
        try:
            s3.put_object(Bucket=QA_BUCKET, Key=f"{deal_id}/{set_id}.json",
                          Body=json.dumps(record).encode(), ContentType="application/json")
        except Exception as e:
            logger.error(f"opt-out: failed to update QA record {deal_id}/{set_id}: {e}")
        try:
            send_email(CHAD_EMAIL,
                       f"Messaging opt-out: {deal_name} (#{deal_id})",
                       f"The counterparty on {deal_name} (deal {deal_id}) chose not to receive "
                       f"question requests. Messaging is now set to Disallow and the buyer was "
                       f"not notified.\n\nPipeline: https://app.pipelinecrm.com/deals/{deal_id}")
        except Exception as e:
            logger.error(f"opt-out: Chad notice failed for {deal_id}: {e}")
        return success_page("Done — you won't receive question requests on this deal.")

    # Deal status action: counterparty says the deal is on hold or cancelled.
    # Consume the link, notify the questioner and Chad. The Pipeline stage is NOT
    # changed automatically — Chad updates it from the notification email.
    deal_action = (params.get("deal_action") or "").strip()
    # still_active answered "No longer available" -> exactly the cancel path.
    still_active_no = ("still_active" in record.get("question_ids", [])
                       and (params.get("a_still_active") or "").strip() == STILL_ACTIVE_NO)
    if still_active_no and deal_action not in ("hold", "cancel"):
        deal_action = "cancel"
    if deal_action in ("hold", "cancel"):
        record["status"] = "answered"
        record["deal_action"] = deal_action
        record["answered_at"] = datetime.now(timezone.utc).isoformat()
        try:
            s3.put_object(Bucket=QA_BUCKET, Key=f"{deal_id}/{set_id}.json",
                          Body=json.dumps(record).encode(), ContentType="application/json")
        except Exception as e:
            logger.error(f"deal-action: failed to update QA record {deal_id}/{set_id}: {e}")
        general_note = (params.get("o_general", "") or "").strip()
        if deal_action == "hold":
            status_line   = "placed this deal on hold"
            asker_subject = f"Update on {deal_name}: on hold"
            chad_subject  = f"Deal HOLD via Q&A: {deal_name} (#{deal_id})"
        else:
            status_line   = "cancelled this deal"
            asker_subject = f"Update on {deal_name}: no longer available"
            chad_subject  = f"Deal CANCEL via Q&A: {deal_name} (#{deal_id})"
        if buyer_email:
            hello = f"Hi {buyer_name.split()[0]}," if buyer_name else "Hi,"
            inner = (
                f'<h2 style="margin:0 0 4px 0;font-size:18px;color:#111;">{deal_name}</h2>'
                f'<p style="margin:0 0 16px 0;color:#4b5563;font-size:14px;">Rather than answering your questions, the counterparty has {status_line}.</p>'
                '<p style="margin:0;color:#4b5563;font-size:13px;">We\'ll let you know if it comes back to market. For similar opportunities, contact Chad Gracia at '
                '<a href="mailto:cgracia@rainmakersecurities.com">cgracia@rainmakersecurities.com</a>.</p>'
            )
            plain = (f"{hello}\n\nRather than answering your questions, the counterparty has {status_line} "
                     f"({deal_name}).\n\nWe'll let you know if it comes back to market. For similar opportunities, "
                     "contact Chad Gracia at cgracia@rainmakersecurities.com.")
            send_email(buyer_email, asker_subject, plain, html=email_html(inner))
        pipeline_link = f"https://app.pipelinecrm.com/deals/{deal_id}"
        chosen_label = ("This deal is on hold" if deal_action == "hold"
                        else STILL_ACTIVE_NO if still_active_no and params.get("deal_action") != "cancel"
                        else "Cancel this deal")
        chad_plain = (
            f"The counterparty on {deal_name} (deal {deal_id}) responded to the Q&A request by choosing "
            f"'{chosen_label}'.\n\n"
            f"Questioner: {buyer_name or '—'} <{buyer_email or '—'}>\nAnswerer: <{seller_email or '—'}>\n"
            + (f"\nPrivate note: {general_note}\n" if general_note else "")
            + f"\nThe questioner was notified. The Pipeline stage was NOT changed — update it here:\n{pipeline_link}"
        )
        send_email(CHAD_EMAIL, chad_subject, chad_plain)
        return success_page("Done — the deal is marked on hold and the questioner has been notified."
                            if deal_action == "hold"
                            else "Done — the deal is cancelled and the questioner has been notified.")

    gp_alloc = _record_gp_alloc(record, deal_id) if "est_valuation" in record.get("question_ids", []) else False
    answerer_role = (_record_answerer_role(record, deal_id) if "deadline" in record.get("question_ids", [])
                     else record.get("answerer_role"))
    answers, public_lines, priv_lines, note_lines, raw_answers = {}, [], [], [], {}
    for qid in record.get("question_ids", []):
        a       = (params.get(f"a_{qid}", "") or "").strip()
        raw_answers[qid] = {"answer": a}
        counter = (params.get(f"c_{qid}", "") or "").strip()
        note    = (params.get(f"o_{qid}", "") or "").strip()
        # A "fees" answer: Accept / Non-negotiable / Counter. Counters fold three
        # numbers (+ optional investment minimum) into the counter string so the
        # email and record pipeline stay unchanged.
        if QA_ANSWER.get(qid, {}).get("type") == "fees" and not counter:
            _m   = (params.get(f"f_man_{qid}", "") or "").strip()
            _c   = (params.get(f"f_carry_{qid}", "") or "").strip()
            _o   = (params.get(f"f_once_{qid}", "") or "").strip()
            _min = (params.get(f"f_min_{qid}", "") or "").strip()
            if a == "Non-negotiable":
                _orig = (params.get(f"orig_{qid}", "") or "").strip()
                a = "Terms non-negotiable — original terms stand" + (f" ({_orig})" if _orig else "")
            else:
                if a == "Counter":
                    a = ""
                _p = []
                if _o: _p.append(f"one-time fee {_o}%")
                if _m: _p.append(f"management fee {_m}%")
                if _c: _p.append(f"carry {_c}%")
                counter = ", ".join(_p)
                if counter and _min:
                    counter += f"; applies for investment minimum of {qa_dollar_in_text(_min)}"
        # An "offer" (bid) counter: append the minimum size the counter price applies to.
        if QA_ANSWER.get(qid, {}).get("type") == "offer" and counter:
            _bmin = (params.get(f"m_{qid}", "") or "").strip()
            if _bmin:
                counter += f"; minimum size for counter terms {qa_dollar_in_text(_bmin)}"
        a = qa_display_answer(qid, a)
        answers[qid] = {"answer": a, "counter": counter, "note": note,
                        "raw": raw_answers[qid]["answer"]}
        pub = []
        if a: pub.append(a)
        if counter: pub.append(f"counter: {counter}")
        public_lines.append(f"- {qa_question_text(qid, gp_alloc, answerer_role)}\n    {'; '.join(pub) if pub else '(no response)'}")
        prv = list(pub)
        if note: prv.append(f"note (Gracia only): {note}")
        priv_lines.append(f"- {qa_question_text(qid, gp_alloc, answerer_role)}\n    {'; '.join(prv) if prv else '(no response)'}")
        if prv:
            note_lines.append(f"- {qa_question_text(qid, gp_alloc, answerer_role)} {'; '.join(prv)}")

    general_note = (params.get("o_general", "") or "").strip()
    if general_note:
        answers["_general_note"] = {"answer": "", "counter": "", "note": general_note}
        priv_lines.append(f"- Note to Gracia Group (private):\n    {general_note}")

    record["status"], record["answers"] = "answered", answers
    record["answered_at"] = datetime.now(timezone.utc).isoformat()
    try:
        s3.put_object(Bucket=QA_BUCKET, Key=f"{deal_id}/{set_id}.json",
                      Body=json.dumps(record).encode(), ContentType="application/json")
    except Exception as e:
        logger.error(f"Failed to update QA record {deal_id}/{set_id}: {e}")

    deal_link     = f"https://ewjul4gl75iopu3yfgxfbmvyoq0tlmqf.lambda-url.us-east-1.on.aws/?deal_id={deal_id}"
    pipeline_link = f"https://app.pipelinecrm.com/deals/{deal_id}"
    company = side = gross = mn = mx = sh = ""
    qa_custom, qa_skipped = qa_answers_to_custom(raw_answers)
    pipeline_updates, pipeline_write_failed = [], False
    jwt = None
    try:
        jwt = get_jwt()
        d  = call_pipeline_api("GET", f"/deals/{deal_id}.json", jwt=jwt).get("data", {})
        cf = d.get("custom_fields", {}) or {}
        if qa_custom:
            _res = call_pipeline_api("PUT", f"/deals/{deal_id}.json",
                                     {"deal": {"custom_fields": qa_custom}}, jwt=jwt)
            if 200 <= (_res.get("status") or 0) < 300:
                publish_fresh_deal(deal_id, jwt)
                pipeline_updates = [
                    {"field": f, "name": QA_FIELD_NAMES.get(f, f), "old": parse_cf(cf, f), "new": v}
                    for f, v in qa_custom.items()
                ]
            else:
                pipeline_write_failed = True
                logger.error(f"QA field write failed for {deal_id}: {_res.get('status')} {_res.get('data')}")
        company = (d.get("company") or {}).get("name", "")
        side    = "Sell" if is_sell(cf) else "Buy"
        gross   = fmt(parse_cf(cf, GROSS_FIELD))
        mn      = fmt(parse_cf(cf, MIN_SIZE_FIELD))
        mx      = fmt(parse_cf(cf, MAX_SIZE_FIELD))
        sh      = fmt(parse_cf(cf, SHARE_COUNT_FIELD))
    except Exception as e:
        logger.error(f"QA deal fetch/field write failed for {deal_id}: {e}")
        if qa_custom and not pipeline_updates:
            pipeline_write_failed = True

    # still_active "Yes": write only LAST_CONFIRMED_FIELD = today. A failure is logged and
    # flagged in Chad's email; it never blocks the answer flow.
    still_active_yes = (answers.get("still_active") or {}).get("raw") == STILL_ACTIVE_YES
    lc_failed_status = None
    if still_active_yes:
        try:
            jwt = jwt or get_jwt()
            _lres = call_pipeline_api("PUT", f"/deals/{deal_id}.json",
                                      {"deal": {"custom_fields": {LAST_CONFIRMED_FIELD: confirmed_today()}}}, jwt=jwt)
            if 200 <= (_lres.get("status") or 0) < 300:
                publish_fresh_deal(deal_id, jwt)
            else:
                lc_failed_status = _lres.get("status")
                logger.error(f"last-confirmed: still_active write failed for {deal_id}: "
                             f"{_lres.get('status')} {str(_lres.get('data'))[:300]}")
        except Exception as e:
            lc_failed_status = "n/a"
            logger.error(f"last-confirmed: still_active write failed for {deal_id}: {e}")
    lc_fail_line = (f"(Last Confirmed write FAILED, HTTP {lc_failed_status})"
                    if lc_failed_status is not None else "")
    still_active_msg = "The counterparty confirmed this order is still active."

    # Internal Pipeline note (never the public deal summary).
    _fields_txt = ", ".join(
        f"{u['name']}: {qa_field_display(u['field'], u['old'])} -> {qa_field_display(u['field'], u['new'])}"
        for u in pipeline_updates) or ("none (field write FAILED)" if pipeline_write_failed else "none")
    note_content = (
        f"Client updated ({datetime.now(timezone.utc).strftime('%Y-%m-%d')}) via buyer Q&A:\n"
        + ("\n".join(note_lines) + "\n" if note_lines else "")
        + (f"Private note to Gracia: {general_note}\n" if general_note else "")
        + f"Fields updated: {_fields_txt}"
    )
    note_failed = False
    try:
        _nres = call_pipeline_api("POST", "/notes.json",
                                  {"note": {"content": note_content, "note_category_id": 69759,
                                            "deal_id": int(deal_id)}}, jwt=jwt or get_jwt())
        if not 200 <= (_nres.get("status") or 0) < 300:
            note_failed = True
            logger.error(f"QA note POST failed for {deal_id}: {_nres.get('status')} {_nres.get('data')}")
    except Exception as e:
        note_failed = True
        logger.error(f"QA note POST failed for {deal_id}: {e}")

    if qa_custom or qa_skipped:
        record["pipeline_updates"] = pipeline_updates
        if pipeline_write_failed:
            record["pipeline_write_failed"] = True
        try:
            s3.put_object(Bucket=QA_BUCKET, Key=f"{deal_id}/{set_id}.json",
                          Body=json.dumps(record).encode(), ContentType="application/json")
        except Exception as e:
            logger.error(f"Failed to store pipeline_updates for {deal_id}/{set_id}: {e}")

    fail_banner = "PIPELINE WRITE FAILED — update these fields manually"
    upd_plain, upd_html = "", ""
    if pipeline_write_failed or pipeline_updates or qa_skipped:
        _p, _h = [], []
        if pipeline_write_failed:
            for f, v in qa_custom.items():
                _p.append(f"- {QA_FIELD_NAMES.get(f, f)}: {qa_field_display(f, v)} (NOT written)")
                _h.append(f"{QA_FIELD_NAMES.get(f, f)}: {qa_field_display(f, v)} (NOT written)")
        for u in pipeline_updates:
            line = f"{u['name']}: {qa_field_display(u['field'], u['old'])} -> {qa_field_display(u['field'], u['new'])}"
            _p.append(f"- {line}")
            _h.append(line.replace("->", "&rarr;"))
        if _p:
            _hdr = "Fields to update manually" if pipeline_write_failed else "Fields updated in Pipeline"
            upd_plain += f"{_hdr}:\n" + "\n".join(_p) + "\n\n"
            upd_html += (f'<div style="font-weight:600;color:#1f2937;font-size:13px;margin-bottom:6px;">{_hdr}</div>'
                         '<ul style="margin:0 0 14px 18px;padding:0;font-size:13px;">'
                         + "".join(f"<li>{x}</li>" for x in _h) + '</ul>')
        if qa_skipped:
            _sk = [f"{qa_question_text(q, gp_alloc, answerer_role)} — {raw}" for q, raw in qa_skipped]
            upd_plain += "Not written (couldn't parse):\n" + "\n".join(f"- {x}" for x in _sk) + "\n\n"
            upd_html += ('<div style="font-weight:600;color:#1f2937;font-size:13px;margin-bottom:6px;">Not written (couldn&rsquo;t parse)</div>'
                         '<ul style="margin:0 0 14px 18px;padding:0;font-size:13px;">'
                         + "".join(f"<li>{html.escape(x)}</li>" for x in _sk) + '</ul>')

    details = []
    if company: details.append(("Company", company))
    if side:    details.append(("Side", side))
    if gross:   details.append(("Price (gross)", f"${gross}"))
    if mn or mx: details.append(("Size", f"${mn or '?'} - ${mx or '?'}"))
    if sh:      details.append(("Shares", sh))
    details_rows = "".join(
        f'<tr><td style="padding:4px 10px;color:#6b7280;">{k}</td>'
        f'<td style="padding:4px 10px;color:#111;">{v}</td></tr>' for k, v in details
    )
    details_html = (
        '<div style="font-weight:600;color:#1f2937;font-size:13px;margin-bottom:6px;">Deal details</div>'
        f'<table style="border-collapse:collapse;width:100%;margin-bottom:18px;font-size:13px;">{details_rows}</table>'
    )

    def qa_rows(include_notes):
        out = ""
        for qid in record.get("question_ids", []):
            ad = answers.get(qid, {})
            parts = []
            if ad.get("answer"):  parts.append(ad["answer"])
            if ad.get("counter"): parts.append(f"counter: {ad['counter']}")
            if include_notes and ad.get("note"):
                parts.append(f'<span style="color:#b45309;">note (Gracia only): {ad["note"]}</span>')
            ans = "; ".join(parts) if parts else "(no response)"
            out += (
                f'<tr><td style="padding:6px 10px;border-bottom:1px solid #eee;color:#374151;">{qa_question_text(qid, gp_alloc, answerer_role)}</td>'
                f'<td style="padding:6px 10px;border-bottom:1px solid #eee;font-weight:600;color:#111;">{ans}</td></tr>'
            )
        return out

    if buyer_email:
        hello = f"Hi {buyer_name.split()[0]}," if buyer_name else "Hi,"
        inner = (
            f'<h2 style="margin:0 0 4px 0;font-size:18px;color:#111;">{deal_name}</h2>'
            '<p style="margin:0 0 16px 0;color:#4b5563;font-size:14px;">The counterparty replied to your questions:</p>'
            + (f'<p style="margin:0 0 16px 0;color:#111;font-size:14px;font-weight:600;">{still_active_msg}</p>'
               if still_active_yes else '') +
            f'<table style="border-collapse:collapse;width:100%;margin-bottom:18px;font-size:14px;">{qa_rows(False)}</table>'
            f'{details_html}'
            f'<a href="{deal_link}" style="display:inline-block;padding:10px 18px;background:#1a1a1a;color:#ffffff;text-decoration:none;border-radius:6px;font-size:14px;">View the deal</a>'
            '<p style="margin:18px 0 0 0;color:#4b5563;font-size:13px;">To move forward, click <b>Bid</b> on the deal page to close, or contact Chad Gracia at '
            '<a href="mailto:cgracia@rainmakersecurities.com">cgracia@rainmakersecurities.com</a>.</p>'
        )
        plain = (f"{hello}\n\nThe counterparty replied on {deal_name}:\n\n"
                 + (f"{still_active_msg}\n\n" if still_active_yes else "") + "\n".join(public_lines)
                 + f"\n\nView the deal: {deal_link}\n\nTo move forward, click Bid on the deal page to close, "
                   "or contact Chad Gracia at cgracia@rainmakersecurities.com.")
        send_email(buyer_email, f"Answers on {deal_name}", plain, html=email_html(inner))

    note_warn = "Pipeline note NOT saved — Q&A answers are only in this email."
    chad_inner = (
        (f'<p style="margin:0 0 12px 0;padding:8px 12px;background:#fef2f2;border:1px solid #fca5a5;border-radius:6px;color:#b91c1c;font-weight:700;">{note_warn}</p>'
         if note_failed else '')
        + (f'<p style="margin:0 0 12px 0;padding:8px 12px;background:#fef2f2;border:1px solid #fca5a5;border-radius:6px;color:#b91c1c;font-weight:700;">{fail_banner}</p>'
         if pipeline_write_failed else '')
        + (f'<p style="margin:0 0 12px 0;padding:8px 12px;background:#fef2f2;border:1px solid #fca5a5;border-radius:6px;color:#b91c1c;font-weight:700;">{lc_fail_line}</p>'
         if lc_fail_line else '')
        + f'<h2 style="margin:0 0 4px 0;font-size:18px;color:#111;">{deal_name}</h2>'
        f'<p style="margin:0 0 14px 0;color:#4b5563;font-size:14px;">Seller answered the buyer Q&amp;A (deal {deal_id}).</p>'
        '<table style="border-collapse:collapse;width:100%;margin-bottom:14px;font-size:13px;">'
        f'<tr><td style="padding:4px 10px;color:#6b7280;">Buyer</td><td style="padding:4px 10px;color:#111;">{buyer_name or "—"} &lt;{buyer_email or "—"}&gt;</td></tr>'
        f'<tr><td style="padding:4px 10px;color:#6b7280;">Seller</td><td style="padding:4px 10px;color:#111;">&lt;{seller_email or "—"}&gt;</td></tr>'
        '</table>'
        f'<table style="border-collapse:collapse;width:100%;margin-bottom:18px;font-size:14px;">{qa_rows(True)}</table>'
        f'{upd_html}'
        f'{details_html}'
        f'<a href="{deal_link}" style="display:inline-block;padding:9px 16px;background:#1a1a1a;color:#ffffff;text-decoration:none;border-radius:6px;font-size:13px;margin-right:8px;">Deal page</a>'
        f'<a href="{pipeline_link}" style="display:inline-block;padding:9px 16px;background:#374151;color:#ffffff;text-decoration:none;border-radius:6px;font-size:13px;">Pipeline</a>'
    )
    chad_plain = (
        (f"{note_warn}\n" if note_failed else "")
        + (f"{fail_banner}\n\n" if pipeline_write_failed else ("\n" if note_failed else ""))
        + (f"{lc_fail_line}\n\n" if lc_fail_line else "")
        + f"Seller answered the buyer Q&A on {deal_name} (deal {deal_id}).\n\n"
        f"Buyer: {buyer_name or '—'} <{buyer_email or '—'}>\nSeller: <{seller_email or '—'}>\n\n"
        + "\n".join(priv_lines) + "\n\n" + upd_plain + f"Deal: {deal_link}\nPipeline: {pipeline_link}"
    )
    send_email(CHAD_EMAIL, f"Buyer Q&A answered: {deal_name} (#{deal_id})", chad_plain, html=email_html(chad_inner))

    return success_page("Answers sent to the buyer.")


def handle_qa_answer_page(qs: dict) -> dict:
    """GET ?qa=answer — the counterparty's tokened page to answer a buyer's questions."""
    deal_id = qs.get("deal_id", "")
    set_id  = qs.get("set", "")
    token   = qs.get("token", "")

    if not (deal_id and set_id and token) or not verify_token(set_id, token):
        return error_page(bad_link_msg(set_id, token, "This link is invalid or has expired."))

    try:
        obj = boto3.client("s3", region_name="us-east-1").get_object(
            Bucket=QA_BUCKET, Key=f"{deal_id}/{set_id}.json")
        record = json.loads(obj["Body"].read().decode())
    except Exception:
        return error_page("This request could not be found.")

    if record.get("status") == "answered":
        return html_response(
            '<h1>Already answered</h1>'
            '<p class="subtitle">You\'ve already answered these questions — thank you. '
            'Gracia has been notified and will follow up if anything else is needed.</p>'
        )

    deal_name  = record.get("deal_name", f"Deal {deal_id}")
    bid_amount = record.get("bid_amount", "")
    bid_size   = record.get("bid_size", "")

    # The counterparty making the offer is the OPPOSITE side of the answerer.
    # Answerer is a seller -> a buyer is offering (a "bid").
    # Answerer is a buyer  -> a seller is offering (an "offer").
    # Use "counterparty" in prose so labels read naturally either way; only bid vs
    # offer switches by side.
    # Legacy record without a stored role — infer from the deal side.
    answerer_role = _record_answerer_role(record, deal_id)
    asker_role = "buyer" if answerer_role == "seller" else "seller"
    offer_word = "bid"   if answerer_role == "seller" else "offer"

    gp_alloc = _record_gp_alloc(record, deal_id) if "est_valuation" in record.get("question_ids", []) else False
    rows = ""
    for qid in record.get("question_ids", []):
        qtext = qa_question_text(qid, gp_alloc, answerer_role)
        atype = QA_ANSWER.get(qid, {}).get("type", "text")
        opts  = QA_ANSWER.get(qid, {}).get("options", [])

        if qid == "accept_bid":
            qtext = f"Would you accept this {offer_word}?"
        elif qid == "qp_accredited":
            qtext = "Which do you qualify as: Qualified Purchaser ($5M+ in investments, or $25M+ entity), Qualified Client ($2.2M+ net worth), or Accredited Investor ($1M+ net worth excluding primary residence, or $200K+ income)?"
        rows += f'<div class="field"><label>{qtext}</label>'
        if atype == "bool":
            rows += (
                f'<label class="opt"><input type="radio" name="a_{qid}" value="Yes"> Yes</label>'
                f'<label class="opt"><input type="radio" name="a_{qid}" value="No"> No</label>'
            )
        elif atype == "choice":
            for o in opts:
                rows += f'<label class="opt"><input type="radio" name="a_{qid}" value="{o}"> {o}</label>'
        elif atype == "offer":
            if bid_amount:
                offer_txt = f"Counterparty offers ${bid_amount}/share"
                if bid_size:
                    offer_txt += f" for {bid_size}"
            else:
                offer_txt = "Counterparty's offer"
            # Original deal price (Direct and Fund structures only) so the answerer can compare.
            _orig_line = ""
            try:
                _jwt3 = get_jwt()
                _ocf = call_pipeline_api("GET", f"/deals/{deal_id}.json", jwt=_jwt3).get("data", {}).get("custom_fields", {}) or {}
                _sraw = _ocf.get(STRUCTURE_FIELD)
                _slist = _sraw if isinstance(_sraw, list) else ([_sraw] if _sraw not in (None, "") else [])
                _sids = {int(float(str(x))) for x in _slist if str(x).strip() != ""}
                if _sids & {DIRECT_STRUCTURE_ID, 5077906}:
                    _og = parse_cf(_ocf, GROSS_FIELD)
                    try:
                        _ogf = float(str(_og).replace(",", "")) if _og not in (None, "") else 0.0
                    except Exception:
                        _ogf = 0.0
                    _orig_line = f"Original price: ${fmt(_ogf)}/share" if _ogf > 0 else "Original price: No price"
            except Exception as _e:
                logger.error(f"QA offer: original price fetch failed for {deal_id}: {_e}")
            if _orig_line:
                offer_txt += f'<br><span style="color:#6b7280;font-size:13px;">{_orig_line}</span>'
            rows += (
                f'<div class="offer">{offer_txt}</div>'
                f'<label class="opt"><input type="radio" name="a_{qid}" value="Accept"> Accept</label>'
                f'<label class="opt"><input type="radio" name="a_{qid}" value="Decline"> Decline</label>'
                f'<input type="text" name="c_{qid}" placeholder="Or counter at $___/share">'
                f'<label class="minbox">Minimum size for counter terms: $ '
                f'<input type="text" name="m_{qid}" placeholder="e.g. 500,000"></label>'
            )
        elif atype == "fees":
            _fm = fmt_input(record.get("fee_man", ""))
            _fc = fmt_input(record.get("fee_carry", ""))
            _fo = fmt_input(record.get("fee_onetime", ""))
            _oo = _om = _oc = ""
            try:
                _jwt2 = get_jwt()
                _dcf = call_pipeline_api("GET", f"/deals/{deal_id}.json", jwt=_jwt2).get("data", {}).get("custom_fields", {}) or {}
                _oo = fmt_input(parse_cf(_dcf, SELLER_FEE_FIELD))
                _om = fmt_input(parse_cf(_dcf, MGMT_FEE_FIELD))
                _oc = fmt_input(parse_cf(_dcf, CARRY_FIELD))
            except Exception as _e:
                logger.error(f"QA fees: original terms fetch failed for {deal_id}: {_e}")
            _pc = lambda v: f"{v}%" if str(v).strip() != "" else "&mdash;"
            _ticket = str(record.get("bid_size", "") or "").strip()
            if _ticket:
                try:
                    _ticket = f"${float(_ticket.replace(',', '').replace('$', '')):,.0f}"
                except Exception:
                    pass
            _prop_lbl = "Proposed terms" + (f" ({_ticket} ticket)" if _ticket else "")
            _orig_str = ", ".join(_b for _b in [
                (f"one-time fee {_oo}%" if _oo != "" else ""),
                (f"management fee {_om}%" if _om != "" else ""),
                (f"carry {_oc}%" if _oc != "" else "")] if _b)
            rows += (
                f'<table class="feetbl">'
                f'<tr><th></th><th>One-time fee</th><th>Mgmt fee</th><th>Carry</th></tr>'
                f'<tr><td class="rowlbl">Original terms</td><td>{_pc(_oo)}</td><td>{_pc(_om)}</td><td>{_pc(_oc)}</td></tr>'
                f'<tr><td class="rowlbl">{_prop_lbl}</td><td>{_pc(_fo)}</td><td>{_pc(_fm)}</td><td>{_pc(_fc)}</td></tr>'
                f'<tr><td class="rowlbl">Countered terms</td>'
                f'<td><input type="number" step="any" class="cinput" name="f_once_{qid}"></td>'
                f'<td><input type="number" step="any" class="cinput" name="f_man_{qid}"></td>'
                f'<td><input type="number" step="any" class="cinput" name="f_carry_{qid}"></td></tr>'
                f'</table>'
                f'<label class="opt-block"><input type="radio" name="a_{qid}" value="Accept"> Accept proposed terms</label>'
                f'<label class="opt-block"><input type="radio" name="a_{qid}" value="Non-negotiable"> Terms non-negotiable (original terms stand)</label>'
                f'<label class="opt-block"><input type="radio" name="a_{qid}" value="Counter"> Counter with the terms entered above</label>'
                f'<label class="minbox">Countered terms apply for investment minimum of: $ '
                f'<input type="text" class="cinput" name="f_min_{qid}" placeholder="e.g. 500,000"></label>'
                f'<input type="hidden" name="orig_{qid}" value="{_orig_str}">'
            )
        elif atype == "date":
            rows += f'<input type="date" name="a_{qid}">'
        elif atype == "number":
            rows += f'<input type="number" step="any" name="a_{qid}" placeholder="Enter a number">'
        elif atype == "dollars":
            rows += (
                '<div style="display:flex;align-items:center;gap:6px;"><span>$</span>'
                f'<input type="number" step="any" name="a_{qid}" placeholder="e.g. 2000000"></div>'
            )
        elif qid == "seller_fee":
            rows += (
                '<div style="display:flex;align-items:center;gap:6px;">'
                f'<input type="text" name="a_{qid}" placeholder="Your answer"><span>%</span></div>'
            )
        elif qid == "est_valuation":
            rows += (
                '<div style="display:flex;align-items:center;gap:6px;"><span>$</span>'
                f'<input type="text" name="a_{qid}" placeholder="e.g. 2.5"><span>B</span></div>'
                '<div style="font-size:12px;color:#6b7280;margin-top:4px;font-weight:400;">'
                'In billions — 2.5 = $2.5B, 0.15 = $150M</div>'
            )
        else:
            rows += f'<input type="text" name="a_{qid}" placeholder="Your answer">'
        rows += '</div>'

    style = (
        "<style>"
        ".opt { display:inline-block; margin:4px 14px 4px 0; font-weight:400; }"
        ".offer { font-size:14px; font-weight:400; color:#1f2937;"
        " background:#f1f4f7; border-left:3px solid #3d5a73;"
        " padding:8px 12px; border-radius:0 6px 6px 0; margin:6px 0 10px 0; }"
        ".feetbl { border-collapse:collapse; margin:6px 0 12px 0; font-size:13px; width:100%; max-width:520px; }"
        ".feetbl th, .feetbl td { padding:6px 10px; border:1px solid #e5e7eb; text-align:center; }"
        ".feetbl th { background:#f8fafc; color:#555; font-weight:600; }"
        ".feetbl td.rowlbl { text-align:left; font-weight:600; color:#1f2937; white-space:nowrap; }"
        ".feetbl input { width:70px; margin-top:0; }"
        ".opt-block { display:block; margin:6px 0; font-weight:400; }"
        ".minbox { display:block; margin-top:8px; margin-left:24px; font-size:13px; color:#555; font-weight:400; }"
        ".minbox input { width:140px; }"
        ".feegrid { display:flex; gap:10px; margin-top:8px; flex-wrap:wrap; }"
        ".feelbl { display:flex; flex-direction:column; font-size:13px; color:#555;"
        " font-weight:400; }"
        ".feelbl input { width:110px; }"
        ".btn-submit { margin-top:8px; padding:12px 20px; border:none; border-radius:8px;"
        " background:#1a1a1a; color:#fff; font-size:15px; cursor:pointer; }"
        ".actrow { margin:4px 0 22px 0; display:flex; gap:10px; flex-wrap:wrap; }"
        ".btn-act { padding:9px 14px; border:1px solid #d1d5db; border-radius:8px;"
        " background:#fff; color:#374151; font-size:13px; cursor:pointer; }"
        ".btn-cancel { border-color:#fca5a5; color:#b91c1c; }"
        ".btn-optout { display:block; margin-top:12px; background:none; border:none;"
        " color:#888; font-size:13px; text-decoration:underline; cursor:pointer; padding:4px 0; }"
        "input[type=text], input[type=number] { margin-top:6px; font-size:15px; }"
        " input[type=date] { margin-top:6px; padding:12px; border:1px solid #ccc; border-radius:8px;"
        " font:inherit; font-size:15px; background:#fff; width:220px; box-sizing:border-box; }"
        " textarea { margin-top:6px; width:100%; box-sizing:border-box; font:inherit; font-size:15px;"
        " padding:12px; border:1px solid #ccc; border-radius:8px; }"
        "</style>"
        "<script>"
        "document.addEventListener('change',function(e){var t=e.target;"
        "if(t.type!=='radio'||t.name.indexOf('a_')!==0)return;"
        "var f=t.closest('.field');if(!f)return;"
        "var ins=f.querySelectorAll('.cinput');if(!ins.length)return;"
        "var lock=(t.value!=='Counter');"
        "ins.forEach(function(i){i.disabled=lock;if(lock)i.value='';});"
        "});"
        "document.addEventListener('input',function(e){var t=e.target;"
        "if(!t.classList||!t.classList.contains('cinput'))return;"
        "var f=t.closest('.field');if(!f)return;"
        "var r=f.querySelector('input[type=radio][value=Counter]');"
        "if(r&&!r.checked){r.checked=true;}"
        "});</script>"
    )

    body = (
        f'<h1>{deal_name}</h1>'
        f'<p class="subtitle">A {asker_role} asked the questions below. Your answers go back to '
        f'them; anything typed in the notes box at the bottom comes only to Gracia Group.</p>'
        f'<form method="POST" action="{QA_SELF_URL}">'
        f'<input type="hidden" name="qa" value="answer">'
        f'<input type="hidden" name="deal_id" value="{deal_id}">'
        f'<input type="hidden" name="set" value="{set_id}">'
        f'<input type="hidden" name="token" value="{token}">'
        f'<div class="actrow">'
        f'<button type="submit" name="deal_action" value="hold" class="btn-act" onclick="return confirm(\'Mark this deal as on hold? The {asker_role} will be notified and no answers will be sent.\')">This deal is on hold</button>'
        f'<button type="submit" name="deal_action" value="cancel" class="btn-act btn-cancel" onclick="return confirm(\'Cancel this deal? The {asker_role} will be notified and no answers will be sent.\')">Cancel this deal</button>'
        f'</div>'
        f'{rows}'
        f'<div class="field"><label>Notes (sent privately to Gracia Group)</label>'
        f'<textarea name="o_general" rows="3" placeholder="Anything you want Gracia Group to know — or forward to the {asker_role}"></textarea></div>'
        f'<button type="submit" class="btn-submit">Send answers</button>'
        f'<button type="submit" name="optout" value="1" class="btn-optout" onclick="return confirm(\'Stop receiving question requests for this deal?\')">Do not send me counterparty questions</button>'
        f'</form>'
    ) + style
    return html_response(body)


# ── Lambda entry point ────────────────────────────────────────────────────────

def lambda_handler(event, context):
    method    = event.get("requestContext", {}).get("http", {}).get("method", "GET").upper()
    qs        = event.get("queryStringParameters") or {}
    body      = event.get("body") or ""
    is_base64 = event.get("isBase64Encoded", False)

    if is_base64 and body:
        body = base64.b64decode(body).decode("utf-8", errors="replace")

    logger.info(f"{method} params={qs} is_base64={is_base64}")

    try:
        if method == "GET":
            if qs.get("qa") == "answer":
                return handle_qa_answer_page(qs)
            return handle_get(qs, event)
        elif method == "POST":
            return handle_post(body, qs, event)
        else:
            return error_page("Method not allowed.")
    except Exception as e:
        logger.error(f"Unhandled error: {e}", exc_info=True)
        return error_page("An unexpected error occurred. Please try again.")
