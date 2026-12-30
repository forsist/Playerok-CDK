import os
import urllib.request
from typing import Optional


def normalize_proxy(raw: str) -> str:
    p = (raw or "").strip()
    if not p:
        return ""
    if "://" not in p:
        p = "http://" + p
    return p


def test_proxy(proxy_url: str, timeout: int = 8) -> tuple[bool, str]:
    proxy = normalize_proxy(proxy_url)
    if not proxy:
        return False, "Прокси не задан"
    try:
        handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        opener = urllib.request.build_opener(handler)
        req = urllib.request.Request("https://api.telegram.org", method="HEAD")
        with opener.open(req, timeout=timeout) as resp:
            return True, f"HTTP {resp.status}"
    except Exception as e:
        return False, str(e)
