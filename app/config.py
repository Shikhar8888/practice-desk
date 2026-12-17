import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("DATA_DIR", ROOT / "data"))
DB_PATH = DATA_DIR / "practice_desk.sqlite3"
FILES_DIR = DATA_DIR / "files"
MODELS_DIR = ROOT / "models"

# Input limits (documented in README "Input limits")
MAX_FILE_MB = int(os.environ.get("MAX_FILE_MB", 25))
MAX_PAGES = int(os.environ.get("MAX_PAGES", 60))
MAX_IMAGE_PIXELS = 40_000_000
MAX_FILES_PER_BATCH = 20
MAX_DOCS_PER_CLIENT = int(os.environ.get("MAX_DOCS_PER_CLIENT", 100))

# Background processing
WORKERS = int(os.environ.get("WORKERS", 2))
PER_FIRM_CONCURRENCY = int(os.environ.get("PER_FIRM_CONCURRENCY", 1))
MAX_ATTEMPTS = int(os.environ.get("MAX_ATTEMPTS", 3))
RETRY_BASE_SECONDS = float(os.environ.get("RETRY_BASE_SECONDS", 2))
LEASE_SECONDS = 300
ALLOW_FAULT_INJECTION = os.environ.get("ALLOW_FAULT_INJECTION", "1") == "1"

# Extraction
OCR_DPI = 150
OCR_DET_MAX_PX = int(os.getenv("OCR_DET_MAX_PX", "0"))  # 0 = detect at full size; detection memory grows ~100 B per pixel
OCR_THREADS = int(os.getenv("OCR_THREADS", "0"))  # 0 = one per visible core; on shared hosts that is the whole machine, and each adds memory
LOW_CONF = 0.85

# Search / answers
CACHE_MAX_ENTRIES = 256
CACHE_TTL_SECONDS = 600
PIPELINE_VERSION = "pd-1"  # bump when chunking/ranking/answer logic changes -> invalidates cache keys
LLM_API_KEY = os.environ.get("GEMINI_API_KEY", "")
LLM_MODEL = os.environ.get("LLM_MODEL", "gemini-2.5-flash")
SESSION_TTL_SECONDS = 7 * 24 * 3600
