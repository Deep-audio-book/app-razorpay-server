"""
Central config loader.
Real values Lambda Environment Variables-la irunthu varum.
Intha file-la secrets ezhutha koodathu.
"""
import os

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _require(key):
    value = os.environ.get(key)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {key}")
    return value


# ── Database ─────────────────────────────────────────────
RDS_HOST    = _require("deepaudio.cru6k4aw4fgi.ap-south-1.rds.amazonaws.com")
DB_USER     = _require("deepaudio")
DB_PASSWORD = _require("deepaudio#2026")
DB_NAME     = _require("deepaudiobooks")

# ── Razorpay API keys ────────────────────────────────────
RZP_TEST_KEY_ID     = _require("rzp_test_Ttb8GqdkiKG25p")
RZP_TEST_KEY_SECRET = _require("N2Dv0II0Csi9TsQNptAnKol0")
RZP_LIVE_KEY_ID     = _require("RZP_LIVE_KEY_ID")
RZP_LIVE_KEY_SECRET = _require("RZP_LIVE_KEY_SECRET")

# ── External APIs ────────────────────────────────────────
PROFILE_API_URL = os.environ.get(
    "PROFILE_API_URL",
    "https://yxsssitk9a.execute-api.ap-south-1.amazonaws.com/deepaudiobooks-v1/server",
)

# ── Plan IDs ─────────────────────────────────────────────
QUARTERLY_PLANS = set(
    filter(None, os.environ.get("QUARTERLY_PLAN_IDS", "plan_U8GpX3MpssPnRW,plan_U8GpX3MpssPnRW").split(","))
)
MONTHLY_PLANS = set(
    filter(None, os.environ.get("MONTHLY_PLAN_IDS", "").split(","))
)


def get_razorpay_keys(staging):
    if staging:
        return RZP_TEST_KEY_ID, RZP_TEST_KEY_SECRET
    return RZP_LIVE_KEY_ID, RZP_LIVE_KEY_SECRET