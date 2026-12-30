import math
import os
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env", encoding="utf-8-sig", interpolate=False)


def setting(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


def base_url() -> str:
    return setting("LLM_BASE_URL", "https://api.deepseek.com").rstrip("/")


def model_temperature(model: str) -> float | None:
    raw = setting(f"LLM_TEMPERATURE_{model}")
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) and 0 <= value <= 2 else None


def limit(key: str, default: int) -> int:
    return max(0, int(setting(key, str(default))))


def limits():
    return {
        "model": limit("HOURLY_MODEL_CALLS", 240),
        "web": limit("HOURLY_WEB_SEARCHES", 60),
        "poi": limit("HOURLY_POI_SEARCHES", 90),
        "turn": limit("MAX_TURN_CALLS", 4),
    }


def public_config():
    host = urlparse(base_url()).hostname
    deepseek = setting("WEB_PROVIDER", "opensearch").lower() == "deepseek"
    if deepseek:
        ready = setting("DEEPSEEK_SEARCH_KEY") or (host == "api.deepseek.com" and setting("LLM_API_KEY"))
    else:
        ready = setting("OPENSEARCH_ENDPOINT") and setting("OPENSEARCH_API_KEY")
    model = setting("LLM_MODEL", "deepseek-v4-pro")
    return dict(
        model=model,
        model_ready=bool(base_url() and model and setting("LLM_API_KEY")),
        web="DeepSeek Search" if deepseek else "阿里云 OpenSearch",
        web_ready=bool(ready),
        poi_ready=bool(setting("AMAP_WEB_SERVICE_KEY")),
        limits=limits(),
    )
