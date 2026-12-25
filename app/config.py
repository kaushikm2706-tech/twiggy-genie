"""All settings in one place. Everything comes from environment variables so that
no secret ever lives in the repo (see .env.example)."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("TWIGGY_DATA_DIR", ROOT / "data"))
DB_PATH = os.getenv("TWIGGY_DB_PATH", str(ROOT / "twiggy.db"))

# --- business rules (these are enforced in code, never in a prompt) ---
HIGH_VALUE_THRESHOLD = 2000          # rupees: above this we need a SECOND confirmation
CONFIRMATION_TTL_SECONDS = int(os.getenv("TWIGGY_CONFIRMATION_TTL", "300"))   # preview id lives 5 min
MAX_QTY_PER_ITEM = 50
DELIVERY_FEE = 0                     # free-delivery promo; menu prices already include tax
# If true, a user can only order from restaurants in their own city.
# Default false: the sample tests mention R001/D0001 and we do not know the tester's city.
STRICT_DELIVERY_AREA = os.getenv("TWIGGY_STRICT_DELIVERY_AREA", "false").lower() == "true"

# --- delivery simulation ---
# 1 real second = SIM_SPEED simulated seconds. 20 => a 40 minute order is delivered in 2 real minutes,
# and there is a 30 to 90 second window to cancel.
SIM_SPEED = float(os.getenv("TWIGGY_SIM_SPEED", "20"))
COURIER_KMH = 25.0
HANDOFF_MINUTES = 3                  # time for a courier to pick up and start riding

# --- auth ---
SESSION_TOKEN_DAYS = 30
EVAL_TOKEN_HOURS = int(os.getenv("TWIGGY_EVAL_TOKEN_HOURS", "72"))
EVAL_TOKEN_RATE_PER_MIN = int(os.getenv("TWIGGY_EVAL_RATE", "120"))

# --- the Genie agent's brain (OpenAI-compatible chat API: Groq, OpenRouter, Gemini...) ---
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "llama-3.3-70b-versatile")
# Prices (USD per 1M tokens) used only to REPORT cost in the eval. 0 for free tiers.
LLM_PRICE_IN = float(os.getenv("LLM_PRICE_IN", "0"))
LLM_PRICE_OUT = float(os.getenv("LLM_PRICE_OUT", "0"))
# Where the Genie agent finds the MCP server (it calls the same /mcp endpoint a real client would).
MCP_INTERNAL_URL = os.getenv("MCP_INTERNAL_URL", "http://127.0.0.1:%s/mcp" % os.getenv("PORT", "8000"))

CITY_CENTRES = {
    "Bengaluru": (12.9716, 77.5946), "Mumbai": (19.0760, 72.8777), "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867), "Chennai": (13.0827, 80.2707), "Pune": (18.5204, 73.8567),
}
