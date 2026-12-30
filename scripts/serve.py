"""Windows-friendly launcher. Opening an already running instance is safe."""
import argparse
import threading
import time
import webbrowser
from urllib.request import urlopen
import json

import uvicorn

from app.config import ROOT


def ready(url):
    try:
        with urlopen(url + "/api/config", timeout=1) as response:
            return {"model_ready", "web_ready", "poi_ready"} <= json.load(response).keys()
    except (OSError, ValueError, AttributeError):
        return False


def open_when_ready(url):
    for _ in range(50):
        if ready(url):
            webbrowser.open(url)
            return
        time.sleep(0.2)


def main():
    parser = argparse.ArgumentParser(description="在本机运行 Brand Agent")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if not (ROOT / "frontend/dist/index.html").is_file():
        parser.error("请先在 frontend 下执行 npm ci 和 npm run build")
    url = f"http://127.0.0.1:{args.port}"
    print(f"Brand Agent  {url}", flush=True)
    if ready(url):
        if not args.no_browser:
            webbrowser.open(url)
        return
    if not args.no_browser:
        threading.Thread(target=open_when_ready, args=(url,), daemon=True).start()
    uvicorn.run("app.main:app", host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()
