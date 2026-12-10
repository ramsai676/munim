"""Settings. Secrets come only from the environment (GROQ_API_KEY); nothing is hard-coded."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("MUNIM_DATA", ROOT / "data"))
DB_PATH = DATA_DIR / "munim.db"
UPLOAD_DIR = DATA_DIR / "uploads"          # outside the web root; files named by SHA-256

# Demo buyer (fictional): Annapurna Cloud Kitchens Pvt Ltd, Hyderabad, Telangana
OUR_NAME = "Annapurna Cloud Kitchens Pvt Ltd"
OUR_GSTIN = "36AAJCM4821K1Z8"

RUN_TOKEN_BUDGET = int(os.environ.get("MUNIM_RUN_TOKENS", "20000"))
DAILY_TOKEN_CAP = int(os.environ.get("MUNIM_DAILY_TOKENS", "400000"))
UPLOADS_PER_HOUR_PER_IP = int(os.environ.get("MUNIM_UPLOADS_PER_HOUR", "20"))
DEMO_MODE = os.environ.get("MUNIM_DEMO", "1") == "1"   # reviewer identity is self-declared in the demo
