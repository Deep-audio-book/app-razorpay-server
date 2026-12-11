"""
Razorpay subscription and rental serverless API.
"""
import json
import base64
import hmac
import hashlib
import logging
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pymysql

import env  # config loader (env.py)

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def utcnow():
    """Naive UTC datetime (MySQL DATETIME-ku)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else None


# ── Entry Point ──────────────────────────────────────────
def api(event, context):
    """
    Lambda entry point.
    1. Razorpay webhook (x-razorpay-signature header irundha) -> razorpayWebhook
    2. Illana event['method'] based routing
    """
    try:
        connection = pymysql.connect(
            host=env.RDS_HOST,
            user=env.DB_USER,
            password=env.DB_PASSWORD,
            database=env.DB_NAME,
            connect_timeout=5,
            cursorclass=pymysql.cursors.DictCursor,
        )
    except pymysql.MySQLError as e:
        logger.error(f"Could not connect to MySQL: {e}")
        return {"status": 0, "message": "DB connection failed"}

    try:
        headers = {str(k).lower(): v for k, v in (event.get("headers") or {}).items()}
        if "x-razorpay-signature" in headers:
            return razorpayWebhook(event, connection, headers)

        method = event.get("method")

        routes = {
            # Subscription
            "createRazorpaySubscription": createRazorpaySubscription,
            # "startRazorpaySubscription":  startRazorpaySubscription,
            "cancelRazorpaySubscription": cancelRazorpaySubscription,
            "getRazorpayStatus":          getRazorpayStatus,
            # Rental (one or more books)
            "createRentalOrder":          createRentalOrder,
            "verifyRentalPayment":        verifyRentalPayment,
            # Access
            "checkAccess":                checkAccess,
            # "getAudioUrl":              getAudioUrl,   # TODO: episode/audio table theriyanum
        }

        handler = routes.get(method)
        if not handler:
            return {"status": 0, "message": f"Unknown method: {method}"}
        return handler(event, connection)
    finally:
        connection.close()


# ── Helpers ──────────────────────────────────────────────
def verify_signature(message, signature, secret):
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def razorpay_request(method, endpoint, key_id, key_secret, payload=None):
    """Razorpay API call - urllib only (no external packages)."""
    url = f"https://api.razorpay.com/v1/{endpoint}"
    encoded = base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
    headers = {"Authorization": f"Basic {encoded}", "Content-Type": "application/json"}
    data = json.dumps(payload).encode("utf-8") if payload else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)

    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode("utf-8")), response.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            error_body = json.loads(raw)
        except ValueError:
            error_body = {"error": {"description": raw}}
        return error_body, e.code


def fetch_profile(user_id):
    """Profile API-la irunthu user profile (result) edukkum."""
    payload = json.dumps({
        "method": "getprofile",
        "user_id": int(user_id),
        "language_id": 0,
    }).encode("utf-8")
    req = urllib.request.Request(
        env.PROFILE_API_URL, data=payload,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("result", {}) or {}


def get_story_id(event):
    """App-la irundhu story_id (illa pazhaya book_id) edukkum."""
    sid = event.get("story_id") or event.get("book_id")
    if not sid:
        raise KeyError("story_id")
    return sid


def get_platform(data):
    """'web' illa 'app'. Anuppala-na 'app' (pazhaya app versions-kaaga)."""
    platform = str(data.get("platform") or "app").strip().lower()
    if platform not in ("web", "app"):
        raise ValueError("platform must be 'web' or 'app'")
    return platform


# storymaster price columns (unga column names vera-na inga mattum maathunga)
PRICE_COLUMNS = {"INR": "price_inr", "USD": "price_usd"}


def get_currency(data):
    currency = str(data.get("currency") or "INR").strip().upper()
    if currency not in PRICE_COLUMNS:
        raise ValueError("currency must be 'INR' or 'USD'")
    return currency


def to_paise(price_inr):
    return int((Decimal(str(price_inr)) * 100).to_integral_value())


def parse_body(event):
    if "body" in event:
        body = event["body"]
        if isinstance(body, str):
            body = json.loads(body)
        return body
    return event


# (currency, staging) -> planmaster column
PLAN_ID_COLUMNS = {
    ("INR", False): "razorpay_plan_id",
    ("INR", True):  "test_razorpay_plan_id",
    ("USD", False): "razorpay_plan_id_usd",
    ("USD", True):  "test_razorpay_plan_id_usd",
}
PLAN_COLS = "plan_id, plan_duration, status, " + ", ".join(PLAN_ID_COLUMNS.values())


def resolve_plan(cur, plan_input, staging, currency="INR"):
    """
    App planmaster.plan_id (1, 2, 3...) anuppum. Server:
      currency + staging vechu PLAN_ID_COLUMNS-la irundhu column edukkum
    Backward compatible: "plan_xxx" (Razorpay plan id) vandha adhaiyum accept pannum.
    returns dict(plan_id, plan_duration, status, rzp_plan_id) or None
    """
    plan_input = str(plan_input).strip()

    if plan_input.startswith("plan_"):
        cur.execute(
            f"""SELECT {PLAN_COLS} FROM planmaster
                WHERE %s IN ({", ".join(PLAN_ID_COLUMNS.values())}) LIMIT 1""",
            (plan_input,),
        )
    elif plan_input.isdigit():
        cur.execute(f"SELECT {PLAN_COLS} FROM planmaster WHERE plan_id = %s LIMIT 1", (int(plan_input),))
    else:
        return None

    row = cur.fetchone()
    if not row:
        return None

    row["rzp_plan_id"] = row[PLAN_ID_COLUMNS[(currency, bool(staging))]]
    return row


def total_count_for(plan_duration, rzp_plan_id=None):
    """
    Billing cycles count (total_count).
    ASSUMPTION: plan_duration number. >= 28 na DAYS (30/90/365), illana MONTHS (1/3/12).
    Parse aagala-na env-la QUARTERLY_PLAN_IDS / MONTHLY_PLAN_IDS fallback.
    """
    try:
        n = int(str(plan_duration).strip())
        if n > 0:
            months = round(n / 30) if n >= 28 else n
            if months <= 1:
                return 12   # monthly -> 12 cycles = 1 year
            if months <= 3:
                return 4    # quarterly -> 4 cycles = 1 year
            return 1        # yearly
    except Exception as err:
        logger.warning(f"plan_duration parse failed: {err}")

    if rzp_plan_id in env.QUARTERLY_PLANS:
        return 4
    if rzp_plan_id in env.MONTHLY_PLANS:
        return 12
    return 1


# ═════════════════════════════════════════════════════════
#  SUBSCRIPTION
# ═════════════════════════════════════════════════════════
def createRazorpaySubscription(event, connection):
    try:
        body = parse_body(event)

        staging = body.get("staging", False)
        user_id = body.get("user_id")
        plan_input = body.get("plan_id")
        platform = get_platform(body)
        currency = get_currency(body)

        logger.info(
            "createSubscription staging=%s user_id=%s "
            "plan_id=%s platform=%s",
            staging, user_id, plan_input, platform
        )

        if not plan_input:
            return {
                "statusCode": 400,
                "body": json.dumps({
                    "status": 0,
                    "message": "plan_id is required",
                }),
            }

        if not user_id:
            return {
                "statusCode": 400,
                "body": json.dumps({
                    "status": 0,
                    "message": "user_id is required",
                }),
            }

        key_id, key_secret = env.get_razorpay_keys(staging)

        # 1. Resolve the local plan.
        with connection.cursor() as cur:
            plan = resolve_plan(
                cur, plan_input, staging, currency
            )

        if not plan:
            return {
                "statusCode": 404,
                "body": json.dumps({
                    "status": 0,
                    "message": "Plan not found",
                }),
            }

        if int(plan["status"]) != 1:
            return {
                "statusCode": 400,
                "body": json.dumps({
                    "status": 0,
                    "message": "Plan is not active",
                }),
            }

        plan_id = plan["plan_id"]
        razorpay_plan_id = plan["rzp_plan_id"]

        if not razorpay_plan_id:
            env_name = PLAN_ID_COLUMNS[
                (currency, bool(staging))
            ]

            return {
                "statusCode": 400,
                "body": json.dumps({
                    "status": 0,
                    "message": (
                        f"planmaster.{env_name} is not set "
                        f"for plan_id={plan_id}"
                    ),
                }),
            }

        # 2. Validate the Razorpay plan.
        razorpay_plan, plan_status = razorpay_request(
            "GET",
            f"plans/{razorpay_plan_id}",
            key_id,
            key_secret,
        )

        if plan_status != 200:
            return {
                "statusCode": 400,
                "body": json.dumps({
                    "status": 0,
                    "message": (
                        "Plan not found in Razorpay. "
                        "Check plan ID and environment."
                    ),
                    "debug": razorpay_plan,
                }),
            }

        item = razorpay_plan.get("item", {})

        if item.get("currency") != currency:
            return {
                "statusCode": 400,
                "body": json.dumps({
                    "status": 0,
                    "message": (
                        f"Razorpay plan currency is not {currency}"
                    ),
                }),
            }

        # Razorpay plan amount is in paise.
        amount_paise = item.get("amount")

        if amount_paise is None:
            return {
                "statusCode": 400,
                "body": json.dumps({
                    "status": 0,
                    "message": "Razorpay plan amount is missing",
                }),
            }

        # Database amount should be stored in rupees.
        amount_rupees = (
            Decimal(str(amount_paise)) / Decimal("100")
        )

        # 3. Check the user's current subscription.
        profile = fetch_profile(user_id) or {}

        audiobook_plan = (
            profile.get("audiobook_plan") or {}
        )

        current_plan_data = (
            audiobook_plan
            if audiobook_plan.get("plan_status") == "Active"
            else None
        )

        total_count = total_count_for(
            plan["plan_duration"],
            razorpay_plan_id,
        )

        current_razorpay_subscription = None
        existing_sub_id = None

        if current_plan_data:
            existing_sub_id = (
                current_plan_data.get(
                    "razorpay_subscription_id"
                )
                or current_plan_data.get("original_order_id")
            )

        if existing_sub_id:
            try:
                existing_sub, existing_status = razorpay_request(
                    "GET",
                    f"subscriptions/{existing_sub_id}",
                    key_id,
                    key_secret,
                )

                if (
                    existing_status == 200
                    and existing_sub.get("status") == "active"
                ):
                    current_razorpay_subscription = (
                        existing_sub["id"]
                    )

            except Exception as err:
                logger.warning(
                    "Could not fetch existing subscription: %s",
                    err,
                )

        # 4. Create the Razorpay subscription.
        options = {
            "plan_id": razorpay_plan_id,
            "total_count": total_count,
            "notes": {
                "user_id": str(user_id),
                "planmaster_id": str(plan_id),
                "platform": platform,
                "currency": currency,
                "type": (
                    "update"
                    if current_razorpay_subscription
                    else "subscription"
                ),
                "prev_subscription_id": (
                    current_razorpay_subscription or ""
                ),
            },
        }

        for note_key, profile_key in (
            ("user_name", "name"),
            ("user_email", "email"),
            ("user_phone", "phone"),
        ):
            value = str(profile.get(profile_key) or "").strip()

            if value:
                options["notes"][note_key] = value[:200]

        subscription, create_status = razorpay_request(
            "POST",
            "subscriptions",
            key_id,
            key_secret,
            payload=options,
        )

        if create_status not in (200, 201):
            return {
                "statusCode": 400,
                "body": json.dumps({
                    "status": 0,
                    "message": "Subscription creation failed",
                    "debug": subscription,
                }),
            }

        razorpay_subscription_id = subscription["id"]

        # 5. Prepare current_end from Razorpay's Unix timestamp.
        current_end = subscription.get("current_end")

        if current_end:
            current_end = datetime.fromtimestamp(
                int(current_end),
                tz=timezone.utc,
            ).replace(tzinfo=None)

        # Save the actual response and returned subscription status.
        payload_json = json.dumps(subscription)

        # 6. Insert one database row per subscription.
        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT id
                FROM razorpay_subscription
                WHERE razorpay_subscription_id = %s
                LIMIT 1
                """,
                (razorpay_subscription_id,),
            )

            existing = cur.fetchone()

            if not existing:
                cur.execute(
                    """
                    INSERT INTO razorpay_subscription (
                        user_id,
                        plan_id,
                        razorpay_subscription_id,
                        razorpay_plan_id,
                        razorpay_status,
                        payload,
                        current_end,
                        platform,
                        currency,
                        amount
                    )
                    VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s
                    )
                    """,
                    (
                        user_id,
                        plan_id,
                        razorpay_subscription_id,
                        razorpay_plan_id,
                        subscription.get("status", "START"),
                        payload_json,
                        current_end,
                        platform,
                        currency,
                        amount_rupees,
                    ),
                )

            connection.commit()

        logger.info(
            "Subscription created and saved: %s",
            razorpay_subscription_id,
        )

        # 7. Return the subscription details to the app.
        return {
            "statusCode": 200,
            "headers": {
                "Content-Type": "application/json"
            },
            "status": 1,
            "subscriptionData": subscription,
            "planData": razorpay_plan,
            "planmasterId": plan_id,
            "razorpayPlanId": razorpay_plan_id,
            "amount": str(amount_rupees),
            "currency": currency,
        }

    except Exception:
        connection.rollback()
        logger.exception("createRazorpaySubscription error")

        return {
            "statusCode": 500,
            "body": json.dumps({
                "status": 0,
                "message": "Unable to create subscription",
            }),
        }



# def startRazorpaySubscription(event, connection):
#     """
#     Save one Razorpay subscription record.

#     Important:
#     This method saves the subscription record.
#     It does not assume that payment has succeeded merely
#     because a subscription ID exists.
#     """
#     try:
#         user_id = event["user_id"]
#         plan_input = event["plan_id"]
#         razorpay_subscription_id = event["razorpay_subscription_id"]
#         staging = event.get("staging", False)
#         platform = get_platform(event)
#         currency = get_currency(event)

#         # Verify checkout signature when required.
#         if env.REQUIRE_SUB_SIGNATURE:
#             payment_id = event.get("razorpay_payment_id")
#             signature = event.get("razorpay_signature")

#             if not payment_id or not signature:
#                 return {
#                     "status": 0,
#                     "message": (
#                         "razorpay_payment_id and "
#                         "razorpay_signature are required"
#                     ),
#                 }

#             _, key_secret = env.get_razorpay_keys(staging)

#             if not verify_signature(
#                 f"{payment_id}|{razorpay_subscription_id}",
#                 signature,
#                 key_secret,
#             ):
#                 return {
#                     "status": 0,
#                     "message": "Invalid signature",
#                 }

#         with connection.cursor() as cur:
#             plan_result = resolve_plan(
#                 cur, plan_input, staging, currency
#             )

#             if not plan_result:
#                 return {
#                     "status": 0,
#                     "message": "Plan not found",
#                 }

#             plan_id = plan_result["plan_id"]

#             # Prefer the server-resolved Razorpay plan ID.
#             razorpay_plan_id = plan_result["rzp_plan_id"]

#             # Use the plan's server-side amount.
#             amount = plan_result.get("amount")

#             # Avoid duplicate rows during retries.
#             cur.execute(
#                 """
#                 SELECT id
#                 FROM razorpay_subscription
#                 WHERE razorpay_subscription_id = %s
#                 LIMIT 1
#                 """,
#                 (razorpay_subscription_id,),
#             )

#             existing = cur.fetchone()

#             if existing:
#                 connection.commit()
#                 return {
#                     "status": 1,
#                     "message": "Subscription record already exists",
#                     "plan_id": plan_id,
#                 }

#             # Fetch subscription details from Razorpay
#             # before trusting its status or current_end.
#             # Use your existing Razorpay API helper here.
#             #
#             # Do not mark payment successful based only on
#             # the client-provided subscription ID.

#             cur.execute(
#                 """
#                 INSERT INTO razorpay_subscription (
#                     user_id,
#                     plan_id,
#                     razorpay_subscription_id,
#                     razorpay_plan_id,
#                     razorpay_status,
#                     payload,
#                     current_end,
#                     platform,
#                     currency,
#                     amount
#                 )
#                 VALUES (
#                     %s, %s, %s, %s, %s,
#                     %s, NULL, %s, %s, %s
#                 )
#                 """,
#                 (
#                     user_id,
#                     plan_id,
#                     razorpay_subscription_id,
#                     razorpay_plan_id,
#                     "START",
#                     None,
#                     platform,
#                     currency,
#                     amount,
#                 ),
#             )

#             connection.commit()

#         return {
#             "status": 1,
#             "message": "Subscription record created",
#             "plan_id": plan_id,
#             "razorpay_subscription_id": razorpay_subscription_id,
#         }

#     except KeyError as e:
#         return {
#             "status": 0,
#             "message": f"{e.args[0]} is required",
#         }

#     except Exception:
#         connection.rollback()
#         logger.exception("startRazorpaySubscription error")

#         return {
#             "status": 0,
#             "message": "Unable to save subscription",
#         }



def cancelRazorpaySubscription(event, connection):
    """
    Default: cancel_at_cycle_end=1 (period mudiyura varaikkum access irukkum - Spotify style).
    Immediate cancel venum-na event-la "cancelAtCycleEnd": false anuppunga.
    """
    try:
        subscription_id = event.get("subscriptionId")
        staging = event.get("staging", False)
        at_cycle_end = bool(event.get("cancelAtCycleEnd", True))

        if not subscription_id:
            return {"status": 0, "message": "subscriptionId is required"}

        key_id, key_secret = env.get_razorpay_keys(staging)

        result, status_code = razorpay_request(
            "POST", f"subscriptions/{subscription_id}/cancel",
            key_id, key_secret,
            payload={"cancel_at_cycle_end": 1 if at_cycle_end else 0},
        )
        logger.info(f"Cancel status={status_code}")

        if status_code == 200 and result.get("id"):
            current_end = result.get("current_end")
            end_dt = datetime.fromtimestamp(current_end, timezone.utc).replace(tzinfo=None) if current_end else None
            new_status = "CANCEL_SCHEDULED" if at_cycle_end else "CANCELLED"

            with connection.cursor() as cur:
                cur.execute(
                    """UPDATE razorpay_subscription
                       SET razorpay_status = %s, current_end = COALESCE(%s, current_end)
                       WHERE razorpay_subscription_id = %s""",
                    (new_status, end_dt, subscription_id),
                )
                connection.commit()
            return {"status": 1, "result": result, "access_until": fmt(end_dt) if at_cycle_end else None}

        return {
            "status": 0,
            "message": result.get("error", {}).get("description", "Cancel failed"),
            "debug": result,
        }

    except Exception as e:
        connection.rollback()
        logger.error(f"cancelRazorpaySubscription error: {e}")
        return {"status": 0, "message": str(e)}


def getRazorpayStatus(event, connection):
    try:
        subscription_id = event.get("subscriptionId")
        if not subscription_id:
            return {"status": 0, "message": "subscriptionId is required"}

        with connection.cursor() as cur:
            cur.execute(
                """SELECT razorpay_status FROM razorpay_subscription
                   WHERE razorpay_subscription_id = %s
                   AND razorpay_status IN ('subscription.cancelled','cancelled','CANCELLED','CANCEL','cancel')
                   LIMIT 1""",
                (subscription_id,),
            )
            result = cur.fetchone()
        return {"status": 1} if result else {"status": 0}
    except Exception as e:
        return {"status": 0, "message": str(e)}


# ═════════════════════════════════════════════════════════
#  RENTAL (one or more books, one payment -> Orders API)
# ═════════════════════════════════════════════════════════

def createRentalOrder(event, connection):
    """
    Create a Razorpay order for one or multiple rental stories.

    - One razorpay_order row for all selected stories.
    - story_ids stored as a JSON array in the database.
    - Amount stored in rupees in the database.
    - Razorpay order amount sent in paise.
    - No book_rentals entries until payment is verified successful.
    """
    try:
        user_id = event["user_id"]
        raw_ids = get_story_id(event)
        platform = get_platform(event)
        currency = get_currency(event)
        price_col = PRICE_COLUMNS[currency]
        staging = event.get("staging", False)

        # Parse comma-separated story IDs.
        story_ids = [
            int(s.strip())
            for s in str(raw_ids).split(",")
            if s.strip()
        ]

        # Remove duplicate story IDs while preserving order.
        story_ids = list(dict.fromkeys(story_ids))

        if not story_ids:
            return {
                "status": 0,
                "message": "story_id is required",
            }

        if len(story_ids) > 50:
            return {
                "status": 0,
                "message": "Maximum 50 items",
            }

        key_id, key_secret = env.get_razorpay_keys(staging)

        items = []
        unavailable = []
        already_rented = []

        with connection.cursor() as cur:

            # Validate all requested stories.
            for story_id in story_ids:

                if get_active_rental(connection, user_id, story_id):
                    already_rented.append(story_id)
                    continue

                cur.execute(
                    f"""
                    SELECT
                        {price_col} AS price,
                        rent_days
                    FROM storymaster
                    WHERE story_id = %s
                    """,
                    (story_id,),
                )

                book = cur.fetchone()

                if (
                    not book
                    or book.get("price") is None
                    or Decimal(str(book["price"])) <= 0
                ):
                    unavailable.append(story_id)
                    continue

                # Assumes storymaster prices are in rupees.
                price_rupees = Decimal(str(book["price"]))
                amount_paise = int(price_rupees * 100)

                items.append({
                    "story_id": story_id,
                    "amount_paise": amount_paise,
                    "rent_days": int(
                        book.get("rent_days")
                        or env.DEFAULT_RENT_DAYS
                    ),
                })

            # Reject the request if any story is unavailable
            # or already rented.
            if unavailable or already_rented:
                return {
                    "status": 0,
                    "message": "Some items cannot be rented",
                    "unavailable": unavailable,
                    "already_rented": already_rented,
                }

            if not items:
                return {
                    "status": 0,
                    "message": "No valid rental items found",
                }

            # Calculate total amount.
            total_paise = sum(
                item["amount_paise"] for item in items
            )

            total_rupees = (
                Decimal(total_paise) / Decimal("100")
            )

            receipt = (
                f"rent_{user_id}_"
                f"{int(datetime.now(timezone.utc).timestamp())}"
            )[:40]

            # Create Razorpay order.
            order, code = razorpay_request(
                "POST",
                "orders",
                key_id,
                key_secret,
                {
                    "amount": total_paise,
                    "currency": currency,
                    "receipt": receipt,
                    "notes": {
                        "user_id": str(user_id),
                        "type": "rental",
                        "platform": platform,
                    },
                },
            )

            if code != 200:
                return {
                    "status": 0,
                    "message": "Order creation failed",
                    "debug": order,
                }

            # Store story IDs as a valid JSON array.
            # Example: [9, 2, 3]
            story_ids_json = json.dumps([
                item["story_id"] for item in items
            ])

            # Store individual rental details in the payload.
            payload = {
                "items": items,
                "rent_days": {
                    str(item["story_id"]): item["rent_days"]
                    for item in items
                },
            }

            # Insert the order into the database.
            cur.execute(
                """
                INSERT INTO razorpay_order (
                    user_id,
                    razorpay_order_id,
                    razorpay_payment_id,
                    story_ids,
                    amount,
                    currency,
                    razorpay_status,
                    payment_status,
                    payment_type,
                    method,
                    receipt,
                    payload,
                    paid_at,
                    platform
                )
                VALUES (
                    %s, %s, NULL, %s, %s, %s,
                    %s, %s, %s, NULL, %s, %s, NULL, %s
                )
                """,
                (
                    user_id,
                    order["id"],
                    story_ids_json,
                    total_rupees,
                    currency,
                    order.get("status", "created"),
                    "created",
                    "rental",
                    order.get("receipt", receipt),
                    json.dumps(payload),
                    platform,
                ),
            )

            connection.commit()

        return {
            "status": 1,
            "message": "Rental order created. Payment is pending.",
            "order": order,
            "total_amount": str(total_rupees),
            "total_amount_paise": total_paise,
            "currency": currency,
            "items": items,
        }

    except KeyError as e:
        connection.rollback()
        return {
            "status": 0,
            "message": f"{e.args[0]} is required",
        }

    except Exception:
        connection.rollback()
        logger.exception("createRentalOrder error")
        return {
            "status": 0,
            "message": "Unable to create rental order",
        }


def mark_rental_paid(connection, order_id, payment_id):
    """verifyRentalPayment and webhook rendum idha use pannum. Idempotent."""
    now = utcnow()
    with connection.cursor() as cur:
        cur.execute(
            """UPDATE book_rentals
               SET status='PAID', razorpay_payment_id=%s, rented_at=%s,
                   expires_at = DATE_ADD(%s, INTERVAL rent_days DAY)
               WHERE razorpay_order_id=%s AND status='CREATED'""",
            (payment_id, now, now, order_id),
        )
        updated = cur.rowcount
        connection.commit()
    return updated


def verifyRentalPayment(event, connection):
    """Oru book / pala books rendukkum."""
    try:
        order_id = event["razorpay_order_id"]
        payment_id = event["razorpay_payment_id"]
        signature = event["razorpay_signature"]
        staging = event.get("staging", False)
        _, key_secret = env.get_razorpay_keys(staging)

        if not verify_signature(f"{order_id}|{payment_id}", signature, key_secret):
            return {"status": 0, "message": "Invalid signature"}

        mark_rental_paid(connection, order_id, payment_id)

        with connection.cursor() as cur:
            cur.execute(
                "SELECT story_id, status, expires_at FROM book_rentals WHERE razorpay_order_id=%s",
                (order_id,),
            )
            rows = cur.fetchall()
        if not rows or any(r["status"] != "PAID" for r in rows):
            return {"status": 0, "message": "Rental not found"}

        return {
            "status": 1,
            "expires_at": fmt(rows[0]["expires_at"]),  # pazhaya app-kaaga
            "items": [{"story_id": r["story_id"], "expires_at": fmt(r["expires_at"])} for r in rows],
        }

    except KeyError as e:
        return {"status": 0, "message": f"{e.args[0]} is required"}
    except Exception as e:
        connection.rollback()
        logger.error(f"verifyRentalPayment error: {e}")
        return {"status": 0, "message": str(e)}


# ═════════════════════════════════════════════════════════
#  ACCESS CHECK (subscription OR rental)
# ═════════════════════════════════════════════════════════
def has_active_subscription(connection, user_id):
    now = utcnow()
    with connection.cursor() as cur:
        cur.execute(
            """SELECT razorpay_status, current_end FROM razorpay_subscription
               WHERE user_id=%s
               AND (razorpay_status = 'ACTIVE'
                    OR (razorpay_status = 'CANCEL_SCHEDULED' AND current_end > %s))
               LIMIT 1""",
            (user_id, now),
        )
        return cur.fetchone() is not None


def get_active_rental(connection, user_id, story_id):
    with connection.cursor() as cur:
        cur.execute(
            """SELECT expires_at FROM book_rentals
               WHERE user_id=%s AND story_id=%s AND status='PAID' AND expires_at > %s
               ORDER BY expires_at DESC LIMIT 1""",
            (user_id, story_id, utcnow()),
        )
        return cur.fetchone()


def user_has_access(connection, user_id, story_id):
    """returns (allowed, via, rental_expires_at)"""
    if has_active_subscription(connection, user_id):
        return True, "subscription", None
    rental = get_active_rental(connection, user_id, story_id)
    if rental:
        return True, "rental", rental["expires_at"]
    return False, None, None


def checkAccess(event, connection):
    try:
        user_id = event["user_id"]
        story_id = get_story_id(event)
        allowed, via, expires = user_has_access(connection, user_id, story_id)
        return {"status": 1, "hasAccess": allowed, "via": via, "rental_expires_at": fmt(expires)}
    except KeyError as e:
        return {"status": 0, "message": f"{e.args[0]} is required"}
    except Exception as e:
        logger.error(f"checkAccess error: {e}")
        return {"status": 0, "message": str(e)}


def getAudioUrl(event, connection):
    """Access irundha mattum short-lived presigned S3 URL kudukkum."""
    try:
        user_id = event["user_id"]
        story_id = get_story_id(event)

        allowed, via, _ = user_has_access(connection, user_id, story_id)
        if not allowed:
            return {"status": 0, "message": "No active subscription or rental"}

        with connection.cursor() as cur:
            # TODO: audio episode table-ku maathanum
            cur.execute("SELECT audio_s3_key FROM storymaster WHERE story_id=%s", (story_id,))
            book = cur.fetchone()
        if not book or not book.get("audio_s3_key"):
            return {"status": 0, "message": "Audio not found"}

        import boto3  # Lambda runtime-la already irukku
        s3 = boto3.client("s3")
        url = s3.generate_presigned_url(
            "get_object",
            Params={"Bucket": env.AUDIO_BUCKET, "Key": book["audio_s3_key"]},
            ExpiresIn=env.AUDIO_URL_TTL,
        )
        return {"status": 1, "url": url, "expires_in": env.AUDIO_URL_TTL, "via": via}

    except KeyError as e:
        return {"status": 0, "message": f"{e.args[0]} is required"}
    except Exception as e:
        logger.error(f"getAudioUrl error: {e}")
        return {"status": 0, "message": str(e)}


# ═════════════════════════════════════════════════════════
#  WEBHOOK (source of truth)
# ═════════════════════════════════════════════════════════
SUB_STATUS_MAP = {
    "subscription.activated": "ACTIVE",
    "subscription.charged":   "ACTIVE",
    "subscription.resumed":   "ACTIVE",
    "subscription.pending":   "PENDING",
    "subscription.halted":    "HALTED",     # payment fail -> access stop
    "subscription.paused":    "PAUSED",
    "subscription.cancelled": "CANCELLED",
    "subscription.completed": "COMPLETED",
}


def razorpayWebhook(event, connection, headers):
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")  # signature RAW body-la thaan verify pannanum

    signature = headers.get("x-razorpay-signature")

    # Live secret / test secret edhu match aagudhu-nu paathu environment theriyum
    if verify_signature(raw, signature, env.RZP_WEBHOOK_SECRET_LIVE):
        staging = False
    elif verify_signature(raw, signature, env.RZP_WEBHOOK_SECRET_TEST):
        staging = True
    else:
        logger.warning("Webhook signature mismatch")
        return {"statusCode": 400, "body": "invalid signature"}

    try:
        payload = json.loads(raw)
        evt = payload.get("event")
        logger.info(f"Webhook event={evt}")

        if evt in SUB_STATUS_MAP:
            handle_subscription_event(connection, payload, evt, staging)
        elif evt == "order.paid":
            order = payload["payload"]["order"]["entity"]
            payment = payload["payload"]["payment"]["entity"]
            mark_rental_paid(connection, order["id"], payment["id"])

        return {"statusCode": 200, "body": "ok"}

    except Exception as e:
        connection.rollback()
        logger.error(f"Webhook processing error: {e}")
        # 500 return panna Razorpay retry pannum
        return {"statusCode": 500, "body": "error"}


def handle_subscription_event(connection, payload, evt, staging):
    sub = payload["payload"]["subscription"]["entity"]
    sub_id = sub["id"]
    new_status = SUB_STATUS_MAP[evt]
    notes = sub.get("notes") or {}
    if isinstance(notes, list):  # Razorpay empty notes-ah [] nu anuppum
        notes = {}

    current_end = sub.get("current_end")
    end_dt = datetime.fromtimestamp(current_end, timezone.utc).replace(tzinfo=None) if current_end else None

    with connection.cursor() as cur:
        cur.execute(
            """UPDATE razorpay_subscription
               SET razorpay_status=%s, current_end=COALESCE(%s, current_end)
               WHERE razorpay_subscription_id=%s""",
            (new_status, end_dt, sub_id),
        )
        # Actual-ah charge aana amount / currency (Razorpay payment-la irundhu)
        if evt == "subscription.charged":
            payment = payload["payload"].get("payment", {}).get("entity", {})
            if payment:
                cur.execute(
                    """UPDATE razorpay_subscription SET amount=%s, currency=%s
                       WHERE razorpay_subscription_id=%s""",
                    (payment.get("amount"), payment.get("currency"), sub_id),
                )
        connection.commit()

    # Plan change: pudhu subscription activate aana, pazhayadha cancel pannu
    prev_id = notes.get("prev_subscription_id")
    if evt == "subscription.activated" and prev_id and prev_id != sub_id:
        try:
            key_id, key_secret = env.get_razorpay_keys(staging)
            _, code = razorpay_request(
                "POST", f"subscriptions/{prev_id}/cancel", key_id, key_secret,
                payload={"cancel_at_cycle_end": 0},
            )
            logger.info(f"Cancelled previous subscription {prev_id}, status={code}")
            with connection.cursor() as cur:
                cur.execute(
                    "UPDATE razorpay_subscription SET razorpay_status='CANCELLED' WHERE razorpay_subscription_id=%s",
                    (prev_id,),
                )
                connection.commit()
        except Exception as err:
            logger.warning(f"Could not cancel previous subscription {prev_id}: {err}")