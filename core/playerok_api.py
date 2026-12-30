import asyncio
import base64
from collections import deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import time
from typing import Any, Callable, Dict, List, Optional
import urllib.parse

from curl_cffi.requests import AsyncSession
from core.database import get_setting


PLAYEROK_UNAVAILABLE = "Серверы Playerok временно недоступны."


class PlayerokUnavailable(RuntimeError):
  def __init__(self):
    super().__init__(PLAYEROK_UNAVAILABLE)


class PlayerokAPI:
  ITEMS_HASH = (
      "86fa669d22aad9fbee0a5b9a0608fe8f296fd6a58bfd6cc88c5f7ce195133ede"
  )
  BALANCE_HASH = (
      "836ba5f37fd9377acacdfe93b879566f87791f8119704ee6844382af69248d48"
  )
  PROFILE_LEGACY_HASH = (
      "895fd356b5f8b78aa62def10ec3b15ac051f7463a0aeebd0ae7a011547966048"
  )
  TESTIMONIALS_HASH = (
      "10faca81708f7983cf733386a1d7d967d71961f0885c50fd07db46704d148d3e"
  )
  ITEM_PRIORITY_STATUSES_HASH = (
      "b922220c6f979537e1b99de6af8f5c13727daeff66727f679f07f986ce1c025a"
  )

  SESSION_REFRESH_ENDPOINT = "https://sapi.playerok.com/auth/v1/auth/refresh"
  _AUTH_COOKIE_NAMES = ("token", "access", "refresh")
  REFRESH_LEAD_SECONDS = 60
  REFRESH_RETRY_COOLDOWN = 30
  REFRESH_THROTTLE_SECONDS = 15
  SESSION_LOCKOUT_SECONDS = 600
  LOTS_CACHE_TTL_SECONDS = 25

  STATUS_BATCHES = [
      ["APPROVED", "PENDING_MODERATION", "PENDING_APPROVAL"],
      ["EXPIRED"],
      ["SOLD"],
      ["DECLINED"],
      ["BLOCKED"],
  ]

  def __init__(
      self,
      cookie_token: str,
      user_agent: str,
      proxy: Optional[str] = None,
      on_cookies_update: Optional[Callable[[Dict[str, str]], Any]] = None,
  ):
    self.url = "https://playerok.com/graphql"
    self.proxy = proxy
    self.my_user_id = None
    self._unsupported_fields = set()
    self.api_errors = deque(maxlen=25)
    self.on_cookies_update = on_cookies_update

    self.consecutive_failures = 0
    self.last_success_ts = time.time()
    self.last_latency_ms = 0
    self.connection_state = "healthy"  # healthy | degraded | fatal
    self.last_fatal_reason = ""

    # Кэш списка лотов (защита от 429 TOO_MANY_REQUESTS)
    self._lots_cache: Optional[dict] = None
    self._lots_cache_ts: float = 0.0

    # Состояние автопродления сессии
    self._auth_lock = asyncio.Lock()
    self._auth_generation = 0
    self._refreshed_at = 0.0
    self._refresh_retry_at = 0.0
    self._refresh_blocked_until = 0.0
    self._access_expires_at: Optional[float] = None
    self.cookies: Dict[str, str] = {}

    self.headers = {
        "User-Agent": user_agent,
        "Accept": "*/*",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "Content-Type": "application/json",
        "Origin": "https://playerok.com",
        "Referer": "https://playerok.com/",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
        "apollo-require-preflight": "true",
        "apollographql-client-name": "web",
        "x-timezone-offset": "-300",
    }
    self._apply_cookie_input(cookie_token)

  # ------------------------------------------------------------------
  # Работа с куками и автопродлением сессии (auth/refresh)
  # ------------------------------------------------------------------

  @staticmethod
  def _decode_jwt_payload(jwt_str: Optional[str]) -> Dict[str, Any]:
    if not jwt_str or not isinstance(jwt_str, str):
      return {}
    parts = jwt_str.split(".")
    if len(parts) < 2:
      return {}
    try:
      seg = parts[1]
      seg += "=" * (-len(seg) % 4)
      decoded = json.loads(base64.urlsafe_b64decode(seg))
      return decoded if isinstance(decoded, dict) else {}
    except Exception:
      return {}

  @staticmethod
  def _parse_cookie_string(raw: str) -> Dict[str, str]:
    raw = str(raw or "").strip()
    if not raw:
      return {}
    if "=" not in raw:
      return {"token": raw}
    out: Dict[str, str] = {}
    for chunk in raw.split(";"):
      item = chunk.strip()
      if "=" not in item:
        continue
      k, v = item.split("=", 1)
      k = k.strip()
      if k:
        out[k] = v.strip()
    return out

  def _serialize_cookies(self) -> str:
    if not self.cookies:
      return ""
    priority = [k for k in ("token", "access", "refresh") if k in self.cookies]
    rest = sorted(k for k in self.cookies if k not in priority)
    return "; ".join(f"{k}={self.cookies[k]}" for k in (*priority, *rest))

  def _apply_cookie_input(self, cookie_token: str) -> None:
    self.cookies = self._parse_cookie_string(cookie_token)
    self._access_expires_at = self._decode_jwt_payload(
        self.cookies.get("access")
    ).get("exp")
    self._refresh_blocked_until = 0.0
    self._refresh_retry_at = 0.0
    self.headers["Cookie"] = self._serialize_cookies()

  def _get_refresh_token(self) -> Optional[str]:
    if self.cookies.get("refresh"):
      return self.cookies["refresh"]
    tok = self.cookies.get("token")
    claims = self._decode_jwt_payload(tok)
    if claims.get("sid") and claims.get("type") != "access":
      return tok
    return None

  @staticmethod
  def _cookie_expired(val: str, attrs: List[str]) -> bool:
    if not val:
      return True
    now_utc = datetime.now(timezone.utc)
    for attr in attrs:
      k, _, v = attr.partition("=")
      k_l, v_s = k.strip().lower(), v.strip()
      try:
        if k_l == "max-age" and int(v_s) <= 0:
          return True
        if k_l == "expires":
          dt = parsedate_to_datetime(v_s)
          if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
          if dt <= now_utc:
            return True
      except Exception:
        continue
    return False

  def _collect_set_cookies(self, resp: Any) -> Dict[str, Optional[str]]:
    hdrs = getattr(resp, "headers", None)
    if hdrs is None:
      return {}
    lines: List[str] = []
    if hasattr(hdrs, "multi_items"):
      try:
        lines = [
            v for k, v in hdrs.multi_items() if str(k).lower() == "set-cookie"
        ]
      except Exception:
        pass
    elif hasattr(hdrs, "get_list"):
      try:
        lines = list(hdrs.get_list("set-cookie") or [])
      except Exception:
        pass
    if not lines:
      single = hdrs.get("set-cookie")
      if isinstance(single, (list, tuple)):
        lines = list(single)
      elif single:
        lines = [single]

    extracted: Dict[str, Optional[str]] = {}
    for line in lines:
      pair, *attrs = str(line).split(";")
      c_name, _, c_val = pair.partition("=")
      c_name, c_val = c_name.strip(), c_val.strip()
      if c_name in self._AUTH_COOKIE_NAMES:
        extracted[c_name] = (
            None if self._cookie_expired(c_val, attrs) else c_val
        )
    return extracted

  def _absorb_auth_cookies(self, resp: Any) -> bool:
    updates = self._collect_set_cookies(resp)
    if not updates:
      return False

    merged = dict(self.cookies)
    for name, val in updates.items():
      if val is None:
        merged.pop(name, None)
      else:
        new_iat = self._decode_jwt_payload(val).get("iat", 0)
        old_iat = self._decode_jwt_payload(merged.get(name)).get("iat", 0)
        if new_iat >= old_iat:
          merged[name] = val

    if merged == self.cookies:
      return False

    self.cookies = merged
    self.headers["Cookie"] = self._serialize_cookies()
    if "access" in updates:
      self._access_expires_at = self._decode_jwt_payload(
          merged.get("access")
      ).get("exp")
    if updates.get("refresh") or updates.get("token"):
      self._refresh_blocked_until = 0.0
    return True

  async def _notify_cookies_update(self) -> None:
    if not self.on_cookies_update:
      return
    try:
      res = self.on_cookies_update(dict(self.cookies))
      if asyncio.iscoroutine(res):
        await res
    except Exception:
      pass

  async def refresh_session(self, generation: Optional[int] = None) -> str:
    async with self._auth_lock:
      if generation is not None and generation != self._auth_generation:
        return "refreshed"

      refresh_tok = self._get_refresh_token()
      now = time.time()
      if not refresh_tok or now < self._refresh_blocked_until:
        return "not-applicable"
      if (
          now < self._refresh_retry_at
          or (now - self._refreshed_at) < self.REFRESH_THROTTLE_SECONDS
      ):
        return "failed"

      cmap = dict(self.cookies)
      cmap["refresh"] = refresh_tok
      cookie_hdr = "; ".join(f"{k}={v}" for k, v in cmap.items())
      hdrs = {
          "accept": "*/*",
          "accept-language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
          "cookie": cookie_hdr,
          "origin": "https://playerok.com",
          "referer": "https://playerok.com/",
          "sec-fetch-dest": "empty",
          "sec-fetch-mode": "cors",
          "sec-fetch-site": "same-site",
          "user-agent": self.headers["User-Agent"],
      }
      proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
      try:
        async with AsyncSession(impersonate="chrome124", timeout=20) as session:
          resp = await session.post(
              self.SESSION_REFRESH_ENDPOINT, headers=hdrs, proxies=proxies
          )
          if (
              resp.status_code == 401
              and resp.headers.get("X-Auth-Refresh") != "skip"
          ):
            await asyncio.sleep(1)
            resp = await session.post(
                self.SESSION_REFRESH_ENDPOINT, headers=hdrs, proxies=proxies
            )
      except Exception:
        self._refresh_retry_at = time.time() + self.REFRESH_RETRY_COOLDOWN
        return "failed"

      if resp.status_code == 204:
        if "refresh" not in self.cookies:
          self.cookies["refresh"] = refresh_tok
          self.headers["Cookie"] = self._serialize_cookies()
        self._absorb_auth_cookies(resp)
        self._refresh_blocked_until = 0.0
        self._refreshed_at = time.time()
        self._auth_generation += 1
        try:
          ttl = (
              float(resp.headers.get("X-Auth-Access-Expires-At"))
              - parsedate_to_datetime(resp.headers.get("Date")).timestamp()
          )
          self._access_expires_at = time.time() + ttl
        except Exception:
          self._access_expires_at = self._decode_jwt_payload(
              self.cookies.get("access")
          ).get("exp") or (time.time() + 600)
        await self._notify_cookies_update()
        return "refreshed"

      if resp.status_code != 401:
        self._refresh_retry_at = time.time() + self.REFRESH_RETRY_COOLDOWN
        return "failed"

      if resp.headers.get("X-Auth-Refresh") == "skip":
        self._refresh_blocked_until = float("inf")
        return "no-refresh-session"

      self._refresh_blocked_until = time.time() + self.SESSION_LOCKOUT_SECONDS
      return "session-ended"

  async def _ensure_fresh_access(self) -> None:
    if not self._get_refresh_token() or time.time() < self._refresh_blocked_until:
      return
    exp = self._access_expires_at
    if exp is not None and (exp - time.time()) > self.REFRESH_LEAD_SECONDS:
      return
    await self.refresh_session(self._auth_generation)

  @staticmethod
  def _is_unauthenticated_payload(data: Any) -> bool:
    if not isinstance(data, dict):
      return False
    errs = data.get("errors") or []
    if any(
        isinstance(e, dict)
        and (e.get("extensions") or {}).get("code") == "UNAUTHENTICATED"
        for e in errs
    ):
      return True
    payload_data = data.get("data")
    return (
        not errs
        and isinstance(payload_data, dict)
        and "viewer" in payload_data
        and payload_data["viewer"] is None
    )

  def update_credentials(self, cookie_token: str, user_agent: str = None):
    self._apply_cookie_input(cookie_token)
    if user_agent:
      self.headers["User-Agent"] = user_agent
    self.my_user_id = None
    self._lots_cache = None
    self._lots_cache_ts = 0.0
    self.consecutive_failures = 0
    self.connection_state = "healthy"
    self.last_fatal_reason = ""

  def _invalidate_lots_cache(self):
    self._lots_cache_ts = 0.0

  def _record_error(self, operation: str, err: str, is_fatal: bool = False):
    ts = time.strftime("%H:%M:%S")
    self.api_errors.append(f"[{ts}] {operation}: {err}")
    self.consecutive_failures += 1
    if is_fatal:
      self.connection_state = "fatal"
      self.last_fatal_reason = err
    elif self.consecutive_failures >= 3:
      self.connection_state = "degraded"
      self.last_fatal_reason = err

  def _record_success(self, latency_ms: int):
    self.consecutive_failures = 0
    self.last_success_ts = time.time()
    self.last_latency_ms = latency_ms
    self.connection_state = "healthy"
    self.last_fatal_reason = ""

  # ------------------------------------------------------------------
  # HTTP / GraphQL транспорт с автоповтором после refresh_session
  # ------------------------------------------------------------------

  async def _gql_persisted(
      self,
      operation: str,
      sha256_hash: str,
      variables: dict = None,
      gql_path: str = "/profile/[username]/products",
      _auth_retried: bool = False,
  ) -> Dict[str, Any]:
    await self._ensure_fresh_access()
    auth_gen = self._auth_generation

    vars_json = json.dumps(variables or {}, separators=(",", ":"))
    ext_json = json.dumps(
        {"persistedQuery": {"version": 1, "sha256Hash": sha256_hash}},
        separators=(",", ":"),
    )
    qs = urllib.parse.urlencode({
        "operationName": operation,
        "variables": vars_json,
        "extensions": ext_json,
    })
    url = f"{self.url}?{qs}"
    headers = {
        k: v
        for k, v in self.headers.items()
        if k.lower() not in ("origin", "content-type")
    }
    headers["x-gql-op"] = operation
    headers["x-gql-path"] = gql_path

    t0 = time.time()
    try:
      async with AsyncSession(impersonate="chrome124", timeout=20) as session:
        proxies = (
            {"http": self.proxy, "https": self.proxy} if self.proxy else None
        )
        resp = await session.get(url, headers=headers, proxies=proxies)
        latency = int((time.time() - t0) * 1000)

        if self._absorb_auth_cookies(resp):
          await self._notify_cookies_update()

        if resp.status_code == 401:
          if (
              not _auth_retried
              and await self.refresh_session(auth_gen) == "refreshed"
          ):
            return await self._gql_persisted(
                operation, sha256_hash, variables, gql_path, _auth_retried=True
            )
          err_msg = f"HTTP 401: {resp.text[:250]}"
          self._record_error(operation, err_msg, is_fatal=True)
          raise RuntimeError(err_msg)

        if resp.status_code == 403:
          err_msg = f"HTTP 403: {resp.text[:250]}"
          if operation == "viewer":
            self._record_error(operation, err_msg, is_fatal=True)
          raise RuntimeError(err_msg)

        if resp.status_code >= 500:
          err_msg = f"HTTP {resp.status_code}: {resp.text[:300]}"
          self._record_error(operation, err_msg, is_fatal=False)
          raise PlayerokUnavailable()

        data = resp.json()
        if not _auth_retried and self._is_unauthenticated_payload(data):
          if await self.refresh_session(auth_gen) == "refreshed":
            return await self._gql_persisted(
                operation, sha256_hash, variables, gql_path, _auth_retried=True
            )

        if "errors" in data:
          err_msg = str(data["errors"])
          low_err = err_msg.lower()
          is_auth_fatal = any(
              k in low_err
              for k in ("unauthenticated", "unauthorized", "invalid token")
          )
          self._record_error(operation, err_msg, is_fatal=is_auth_fatal)
          raise RuntimeError(f"GraphQL Error [{operation}]: {err_msg}")

        self._record_success(latency)
        return data.get("data", {})
    except PlayerokUnavailable:
      raise
    except (OSError, json.JSONDecodeError) as e:
      self._record_error(operation, f"Сетевой сбой / таймаут: {e}")
      raise PlayerokUnavailable() from e
    except Exception as e:
      if "HTTP " not in str(e) and "GraphQL Error" not in str(e):
        self._record_error(
            operation, f"Сетевой сбой / таймаут: {e}", is_fatal=False
        )
      raise

  async def _gql(
      self,
      operation: str,
      query: str,
      variables: dict = None,
      _auth_retried: bool = False,
  ) -> Dict[str, Any]:
    await self._ensure_fresh_access()
    auth_gen = self._auth_generation

    payload = {
        "operationName": operation,
        "query": query,
        "variables": variables or {},
    }
    headers = {**self.headers, "x-gql-op": operation}
    t0 = time.time()
    try:
      async with AsyncSession(impersonate="chrome124", timeout=20) as session:
        proxies = (
            {"http": self.proxy, "https": self.proxy} if self.proxy else None
        )
        resp = await session.post(
            self.url,
            json=payload,
            headers=headers,
            proxies=proxies,
        )
        latency = int((time.time() - t0) * 1000)

        if self._absorb_auth_cookies(resp):
          await self._notify_cookies_update()

        if resp.status_code == 401:
          if (
              not _auth_retried
              and await self.refresh_session(auth_gen) == "refreshed"
          ):
            return await self._gql(
                operation, query, variables, _auth_retried=True
            )
          err_msg = f"HTTP {resp.status_code}: {resp.text[:250]}"
          self._record_error(operation, err_msg, is_fatal=True)
          raise RuntimeError(err_msg)

        if resp.status_code == 403:
          err_msg = f"HTTP {resp.status_code}: {resp.text[:250]}"
          if operation == "viewer":
            self._record_error(operation, err_msg, is_fatal=True)
          raise RuntimeError(err_msg)

        if resp.status_code >= 500:
          err_msg = f"HTTP {resp.status_code}: {resp.text[:300]}"
          self._record_error(operation, err_msg, is_fatal=False)
          raise PlayerokUnavailable()

        data = resp.json()
        if not _auth_retried and self._is_unauthenticated_payload(data):
          if await self.refresh_session(auth_gen) == "refreshed":
            return await self._gql(
                operation, query, variables, _auth_retried=True
            )

        if "errors" in data:
          err_msg = str(data["errors"])
          low_err = err_msg.lower()
          is_auth_fatal = any(
              k in low_err
              for k in ("unauthenticated", "unauthorized", "invalid token")
          ) or ("forbidden" in low_err and operation == "viewer")
          self._record_error(operation, err_msg, is_fatal=is_auth_fatal)
          raise RuntimeError(f"GraphQL Error [{operation}]: {err_msg}")

        self._record_success(latency)
        return data.get("data", {})
    except PlayerokUnavailable:
      raise
    except (OSError, json.JSONDecodeError) as e:
      self._record_error(operation, f"Сетевой сбой / таймаут: {e}")
      raise PlayerokUnavailable() from e
    except Exception as e:
      if "HTTP " not in str(e) and "GraphQL Error" not in str(e):
        self._record_error(
            operation, f"Сетевой сбой / таймаут: {e}", is_fatal=False
        )
      raise

  # ------------------------------------------------------------------
  # Методы аккаунта, баланса, товаров и сделок
  # ------------------------------------------------------------------

  async def get_local_balance(self) -> Dict[str, float]:
    try:
      data = await self._gql_persisted(
          "viewerLocalBalance", self.BALANCE_HASH, {}
      )
      bal = (data.get("viewer") or {}).get("balance") or {}
      avail = float(bal.get("available") or 0)
      frozen = float(bal.get("frozen") or bal.get("pendingIncome") or 0)
      return {
          "available": avail,
          "frozen": frozen,
          "total": round(avail + frozen, 2),
      }
    except Exception:
      return {"available": 0.0, "frozen": 0.0, "total": 0.0}

  async def get_profile_legacy(self, username: str) -> dict:
    try:
      data = await self._gql_persisted(
          "profileLegacyUser",
          self.PROFILE_LEGACY_HASH,
          {"username": username, "hasSupportAccess": False},
          gql_path="/profile/[username]/reviews",
      )
      return data.get("user") or {}
    except Exception:
      return {}

  async def get_account_info(self) -> dict:
    query = """
        query viewer {
          viewer {
            id
            username
            email
            createdAt
            balance {
              available
            }
          }
        }
        """
    data = await self._gql("viewer", query)
    viewer = data.get("viewer") or {}

    if not viewer or not viewer.get("id"):
      self._record_error(
          "viewer", "Пустой ответ viewer (сессия истекла)", is_fatal=True
      )
      raise RuntimeError("Сессия истекла: viewer вернул пустой ответ")

    self.my_user_id = viewer.get("id")
    username = viewer.get("username")
    bal = viewer.get("balance") or {}
    avail = float(bal.get("available") or 0)
    frozen = float(bal.get("frozen") or 0)

    try:
      local_bal = await self.get_local_balance()
      if local_bal["available"] > 0 or local_bal["frozen"] > 0:
        avail = local_bal["available"]
        frozen = local_bal["frozen"]
    except Exception:
      pass

    rating = "—"
    reviews_count = "—"
    if username:
      legacy = await self.get_profile_legacy(username)
      if legacy:
        prof = legacy.get("profile") or {}
        if prof.get("rating") is not None:
          rating = prof["rating"]
        if prof.get("testimonialCounter") is not None:
          reviews_count = prof["testimonialCounter"]

        l_bal = legacy.get("balance") or {}
        if l_bal:
          avail = float(l_bal.get("available") or avail)
          frozen = float(
              l_bal.get("pendingIncome") or l_bal.get("frozen") or frozen
          )

    return {
        "id": self.my_user_id,
        "username": username,
        "email": viewer.get("email") or "—",
        "createdAt": (viewer.get("createdAt") or "")[:19].replace("T", " "),
        "rating": rating,
        "reviewsCount": reviews_count,
        "balance": {
            "available": avail,
            "frozen": frozen,
            "total": round(avail + frozen, 2),
        },
    }

  async def get_all_lots_detailed(self, force_refresh: bool = False) -> dict:
    now = time.monotonic()
    if (
        not force_refresh
        and self._lots_cache is not None
        and (now - self._lots_cache_ts) < self.LOTS_CACHE_TTL_SECONDS
    ):
      return self._lots_cache

    try:
      if not self.my_user_id:
        info = await self.get_account_info()
        self.my_user_id = info.get("id")

      grouped = {
          "active": [],
          "blocked": [],
          "completed": [],
          "expired": [],
          "pending": [],
      }
      seen_ids = set()

      for statuses in self.STATUS_BATCHES:
        cursor = None
        while True:
          pagination: Dict[str, Any] = {"first": 16}
          if cursor:
            pagination["after"] = cursor

          variables = {
              "pagination": pagination,
              "filter": {
                  "userId": self.my_user_id,
                  "status": statuses,
                  "withOfficial": False,
              },
              "showForbiddenImage": True,
          }
          try:
            data = await self._gql_persisted(
                "items",
                self.ITEMS_HASH,
                variables,
                gql_path="/profile/[username]/products",
            )
          except RuntimeError as e:
            msg = str(e)
            if "403" in msg or "FORBIDDEN" in msg or "does not exist" in msg:
              print(
                  f"[Items] Статус {statuses} недоступен (403/enum), пропускаю."
              )
              break
            raise

          items_conn = data.get("items") or {}
          edges = items_conn.get("edges") or []

          for edge in edges:
            node = edge["node"]
            nid = node.get("id")
            if nid in seen_ids:
              continue
            seen_ids.add(nid)

            node.setdefault("canBump", True)
            node.setdefault("slug", nid)
            node.setdefault("declineReason", "")

            st = (node.get("status") or "").upper()
            if st in ("DECLINED", "BLOCKED"):
              grouped["blocked"].append(node)
            elif st in ("APPROVED", "ACTIVE"):
              grouped["active"].append(node)
            elif st == "EXPIRED":
              grouped["expired"].append(node)
            elif st in ("SOLD", "ARCHIVE", "CLOSED"):
              grouped["completed"].append(node)
            else:
              grouped["pending"].append(node)

          page_info = items_conn.get("pageInfo") or {}
          if not page_info.get("hasNextPage") or not page_info.get("endCursor"):
            break
          cursor = page_info["endCursor"]

      self._lots_cache = grouped
      self._lots_cache_ts = now
      return grouped
    except RuntimeError as e:
      if (
          ("429" in str(e) or "TOO_MANY_REQUESTS" in str(e))
          and self._lots_cache is not None
      ):
        return self._lots_cache
      raise

  async def get_item_by_id(
      self, item_id: str, force_refresh: bool = False
  ) -> Optional[dict]:
    grouped = await self.get_all_lots_detailed(force_refresh=force_refresh)
    for cat_items in grouped.values():
      for it in cat_items:
        if it["id"] == item_id:
          return it
    return None

  async def get_item_priority_statuses(
      self, item_id: str, item_price: int | str
  ) -> List[dict]:
    data = await self._gql_persisted(
        "itemPriorityStatuses",
        self.ITEM_PRIORITY_STATUSES_HASH,
        {"itemId": item_id, "price": int(item_price)},
        gql_path="/products/[slug]",
    )
    return data.get("itemPriorityStatuses") or []

  async def bump_item(
      self,
      item_id: str,
      priority_status_id: Optional[str] = None,
      item_price: Optional[int | str] = None,
      transaction_provider_id: str = "LOCAL",
      payment_method_id: Optional[str] = None,
  ) -> bool:
    if not priority_status_id:
      if item_price is None:
        it = await self.get_item_by_id(item_id)
        if not it:
          raise RuntimeError(f"Товар {item_id} не найден для поднятия")
        item_price = it.get("price") or it.get("rawPrice") or 0
      statuses = await self.get_item_priority_statuses(item_id, item_price)
      if not statuses:
        raise RuntimeError(
            f"Нет доступных статусов приоритета для товара {item_id}"
        )
      priority_status_id = statuses[0]["id"]

    query = """
        mutation increaseItemPriorityStatus($input: PublishItemInput!) {
          increaseItemPriorityStatus(input: $input) {
            id
            status
            __typename
          }
        }
        """
    await self._gql(
        "increaseItemPriorityStatus",
        query,
        {
            "input": {
                "itemId": item_id,
                "priorityStatuses": [priority_status_id],
                "transactionProviderData": {
                    "paymentMethodId": payment_method_id
                },
                "transactionProviderId": transaction_provider_id,
            }
        },
    )
    self._invalidate_lots_cache()
    return True

  async def publish_item(
      self,
      item_id: str,
      priority_status_id: Optional[str] = None,
      transaction_provider_id: str = "LOCAL",
  ) -> bool:
    if not priority_status_id:
      it = await self.get_item_by_id(item_id)
      item_price = (it or {}).get("price") or (it or {}).get("rawPrice") or 0
      statuses = await self.get_item_priority_statuses(item_id, item_price)
      if not statuses:
        raise RuntimeError(
            f"Нет доступных статусов приоритета для публикации {item_id}"
        )
      priority_status_id = statuses[0]["id"]

    query = """
        mutation publishItem($input: PublishItemInput!) {
          publishItem(input: $input) {
            id
            status
            __typename
          }
        }
        """
    await self._gql(
        "publishItem",
        query,
        {
            "input": {
                "itemId": item_id,
                "priorityStatuses": [priority_status_id],
                "transactionProviderId": transaction_provider_id,
            }
        },
    )
    self._invalidate_lots_cache()
    return True

  async def unpublish_item(self, item_id: str) -> bool:
    query = """
        mutation archiveItem($input: ArchiveItemInput!) {
          archiveItem(input: $input) { id status }
        }
        """
    await self._gql("archiveItem", query, {"input": {"id": item_id}})
    self._invalidate_lots_cache()
    return True

  async def _notification_query(self, operation, query, variables, optional):
    """Keep polling on API versions that lack a notification field."""
    while True:
      fields = [k for k in optional if (operation, k) not in self._unsupported_fields]
      selection = " ".join(optional[k] for k in fields)
      try:
        return await self._gql(operation, query.replace("#extra", selection), variables)
      except RuntimeError as exc:
        error = str(exc).lower()
        if not any(s in error for s in ("cannot query field", "unknown field", "graphql_validation_failed")):
          raise
        # Drop only unsupported selections, never retry network/auth errors.
        bad = [k for k in fields if any(
            word.lower() in error for word in optional[k].split() if word not in ("{", "}", "id")
        )]
        if not bad and fields:
          # Some validation errors omit the offending field name.
          bad = fields[-1:]
        if not bad:
          raise
        self._unsupported_fields.update((operation, k) for k in bad)

  async def _fetch_deals_by_statuses(
      self, statuses: Optional[List[str]] = None, limit: int = 40
  ) -> List[dict]:
    if not self.my_user_id:
      info = await self.get_account_info()
      self.my_user_id = info.get("id")

    query = """
        query userDeals($pagination: Pagination, $filter: ItemDealFilter!) {
          deals(pagination: $pagination, filter: $filter) {
            edges {
              node {
                id
                status
                #extra
                item { id name price }
                chat { id }
                user { id username }
              }
            }
          }
        }
        """
    flt = {"userId": self.my_user_id}
    if statuses:
      flt["status"] = statuses

    data = await self._notification_query(
        "userDeals", query, {"pagination": {"first": limit}, "filter": flt},
        {"hasProblem": "hasProblem", "logs": "logs { event createdAt user { role } }"},
    )
    edges = data.get("deals", {}).get("edges", [])

    result = []
    for e in edges:
      node = e["node"]
      item_obj = node.get("item") or {}
      node.setdefault("quantity", 1)
      node["price"] = float(item_obj.get("price") or 0)
      result.append(node)
    return result

  async def get_recent_deals(self, limit: int = 40) -> List[dict]:
    return await self._fetch_deals_by_statuses(None, limit=limit)

  async def get_deal_by_id(self, deal_id: str) -> Optional[dict]:
    deals = await self.get_recent_deals(limit=60)
    for d in deals:
      if d["id"] == deal_id:
        return d
    return None

  async def get_paid_deals(self) -> List[dict]:
    return await self._fetch_deals_by_statuses(["PAID"], limit=30)

  async def get_unconfirmed_deals(self) -> List[dict]:
    return await self._fetch_deals_by_statuses(["SENT"], limit=50)

  async def get_recent_reviews(self, limit: int = 20) -> List[dict]:
    if not self.my_user_id:
      info = await self.get_account_info()
      self.my_user_id = info.get("id")

    variables = {
        "pagination": {"first": limit},
        "filter": {
            "userId": self.my_user_id,
            "hasComment": False,
            "status": ["APPROVED"],
        },
        "sort": {"direction": "DESC", "field": "createdAt"},
        "hasSupportAccess": False,
    }
    try:
      data = await self._gql_persisted(
          "testimonials",
          self.TESTIMONIALS_HASH,
          variables,
          gql_path="/profile/[username]/reviews",
      )
      edges = (data.get("testimonials") or {}).get("edges", [])
      result = []
      for e in edges:
        node = e.get("node") or {}
        deal = node.get("deal") or {}
        item = deal.get("item") or node.get("item") or {}
        creator = node.get("creator") or node.get("user") or {}
        result.append({
            "id": node.get("id"),
            "rating": node.get("rating", 5),
            "text": node.get("text") or "Без текста",
            "createdAt": node.get("createdAt") or "",
            "user": {"username": creator.get("username") or "Покупатель"},
            "item": {"name": item.get("name") or "Товар"},
        })
      return result
    except Exception:
      return []

  async def get_unread_chats(self) -> List[dict]:
    query = """
        query userChats($pagination: Pagination) {
          chats(pagination: $pagination) {
            edges {
              node {
                id
                lastMessage {
                  id
                  text
                  #extra
                  file { id url }
                  user { id username }
                }
              }
            }
          }
        }
        """
    data = await self._notification_query(
        "userChats", query, {"pagination": {"first": 25}},
        {"deal": "deal { id }", "moderator": "moderator { id }", "createdAt": "createdAt"},
    )
    return [e["node"] for e in data.get("chats", {}).get("edges", [])]

  async def get_chat_messages(self, chat_id: str, limit: int = 15) -> List[dict]:
    query = """
        query chatMessages($filter: ChatMessageFilter!, $pagination: Pagination) {
          chatMessages(filter: $filter, pagination: $pagination) {
            edges {
              node {
                id
                text
                createdAt
                user { id username }
                file { id url }
              }
            }
          }
        }
        """
    try:
      data = await self._gql(
          "chatMessages",
          query,
          {
              "filter": {"chatId": chat_id},
              "pagination": {"last": limit},
          },
      )
    except RuntimeError:
      data = await self._gql(
          "chatMessages",
          query,
          {
              "filter": {"chatId": chat_id},
              "pagination": {"first": limit},
          },
      )

    edges = (data.get("chatMessages") or {}).get("edges", [])
    messages = [e["node"] for e in edges]
    messages.sort(key=lambda m: m.get("createdAt") or "")
    return messages

  async def send_message(
      self, chat_id: str, text: str, use_branding: bool = True
  ):
    final_text = text
    if use_branding and await get_setting("branding_enabled") == "1":
      brand = (await get_setting("branding_text")).strip()
      if brand:
        final_text = f"{text}\n\n{brand}"

    query = """
        mutation createChatMessage($input: CreateChatMessageInput!) {
          createChatMessage(input: $input) { id }
        }
        """
    await self._gql(
        "createChatMessage",
        query,
        {"input": {"chatId": chat_id, "text": final_text}},
    )

  async def confirm_deal_sent(self, deal_id: str):
    query = """
        mutation updateDeal($input: UpdateItemDealInput!) {
          updateDeal(input: $input) { id status }
        }
        """
    result = await self._gql(
        "updateDeal", query, {"input": {"id": deal_id, "status": "SENT"}}
    )
    updated = (result or {}).get("updateDeal") or {}
    return updated.get("id") == deal_id and updated.get("status") == "SENT"
