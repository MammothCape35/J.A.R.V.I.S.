import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
XAI_API_KEY = os.environ.get("XAI_API_KEY", "")

ELEVEN_API_KEY = os.environ.get("ELEVENLABS_API_KEY", "")
ELEVEN_VOICE_ID = os.environ.get("ELEVENLABS_VOICE_ID", "DHdk2Lb9RcFmnvadCSLY")
DEFAULT_USER_NAME = os.environ.get("DEFAULT_USER_NAME", None)
DEFAULT_USER_PRONOUNCE = os.environ.get("DEFAULT_USER_PRONOUNCE", None)
HA_URL = os.environ.get("HA_URL", "")
HA_TOKEN = os.environ.get("HA_TOKEN", "")

DB_PATH = os.environ.get("DB_PATH", str(BASE_DIR / "memory.db"))

CAPABILITIES = {
    "home_assistant": bool(HA_URL and HA_TOKEN),
    "tts": bool(ELEVEN_API_KEY),
    "vision": False,
    "local_llm": False,
}
