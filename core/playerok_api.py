import asyncio
import base64
from collections import deque
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
import json
import time
from typing import Any, Callable, Dict, List, Optional
import urllib.parse

from curl_cffi.requests import AsyncSession
from core.database import get_setting
from core.lot_details import _fetch_item
from core.chat_media import download_image, normalize_media, upload_image


PLAYEROK_UNAVAILABLE = "Серверы Playerok временно недоступны."


class PlayerokUnavailable(RuntimeError):
  def __init__(self):
    super().__init__(PLAYEROK_UNAVAILABLE)


class PlayerokAPI:
  ITEMS_HASH = (
      "3f20c731f8f769a094ee3fa32e09f8e12250357e9a4f0ebb4e6988e7a0bb9260"
  )
  BALANCE_HASH = (
      "a11039bbf514e8b9cb9901efbd81553574fab3bdcb75713afec40fb8de676d10"
  )
  PROFILE_LEGACY_HASH = (
      "48cadfa521497f9445eaa9abda29a4251149636d9393f536165889a61e332384"
  )
  TESTIMONIALS_HASH = (
      "773d40b7efec82a4b86021ba8bcaa462f68eb236e255926f2168c5cd4685e881"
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
    self._plain_operations = set()
    self._deal_locks = [asyncio.Lock() for _ in range(32)]
    self._deals_cache = None
    self._sales_totals_cache = None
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
    self._deals_cache = None
    self._sales_totals_cache = None
    self._lots_cache_ts = 0.0
    self.consecutive_failures = 0
    self.connection_state = "healthy"
    self.last_fatal_reason = ""

  def _invalidate_lots_cache(self):
    self._lots_cache = None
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

        if resp.status_code == 429:
          self._record_error(operation, "HTTP 429: TOO_MANY_REQUESTS")
          raise RuntimeError("HTTP 429: TOO_MANY_REQUESTS")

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

        if resp.status_code == 429:
          self._record_error(operation, "HTTP 429: TOO_MANY_REQUESTS")
          raise RuntimeError("HTTP 429: TOO_MANY_REQUESTS")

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
          "viewerBalance", self.BALANCE_HASH, {}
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
          "user",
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
            balance { available frozen pendingIncome }
            #extra
          }
        }
        """
    data = await self._notification_query(
        "viewer", query, {}, {"profile": "profile { rating testimonialCounter }"}
    )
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
    frozen = float(bal.get("frozen") or bal.get("pendingIncome") or 0)
    profile = viewer.get("profile") or {}
    if not profile and username:
      profile = (await self.get_profile_legacy(username)).get("profile") or {}
    rating = profile.get("rating")
    reviews_count = profile.get("testimonialCounter")
    if rating is None:
      rating = "нет оценок"
    if reviews_count is None:
      reviews_count = "нет данных"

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

  # Fields and operation names follow playerokapi/_queries.py.
  _ITEMS_QUERY = """
    query items($filter: ItemFilter, $pagination: Pagination, $showForbiddenImage: Boolean) {
      items(filter: $filter, pagination: $pagination) {
        edges { node { ... on MyItemProfile {
          id slug priority status name price rawPrice statusExpirationDate
          quantity { stock }
          attachment(showForbiddenImage: $showForbiddenImage) { id url }
          user { id username rating testimonialCounter }
          game { name } category { name } createdAt approvalDate
          viewsCounter dealsCounter keepInSale
        } } }
        pageInfo { endCursor hasNextPage }
      }
    }"""
  _TARIFFS_QUERY = """
    query itemPriorityStatuses($itemId: UUID, $price: NonNegativeFloat!) {
      itemPriorityStatuses(itemId: $itemId, price: $price) {
        id price name type
      }
    }"""

  async def _read_query(self, name, digest, query, variables, path):
    # Only switch on explicit APQ errors. Never retry writes or transport failures.
    if name not in self._plain_operations:
      try:
        return await self._gql_persisted(name, digest, variables, gql_path=path)
      except RuntimeError as exc:
        error = str(exc).lower().replace("_", "").replace(" ", "")
        if "persistedquerynotfound" not in error and "persistedquerynotsupported" not in error:
          raise
        self._plain_operations.add(name)
    return await self._gql(name, query, variables)

  async def get_all_lots_detailed(self, force_refresh: bool = False, *, relist_only: bool = False) -> dict:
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

      # An expiry check needs only expired lots and reactivated ones. In
      # particular, do not page through the full sale history every 3 minutes.
      batches = (["EXPIRED"], ["APPROVED"]) if relist_only else self.STATUS_BATCHES
      for statuses in batches:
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
              },
              "showForbiddenImage": True,
          }
          try:
            data = await self._read_query(
                "items", self.ITEMS_HASH, self._ITEMS_QUERY, variables, "/profile/[username]/products"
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
            node = edge.get("node") or {}
            nid = node.get("id")
            if not nid or nid in seen_ids:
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
          if not page_info.get("hasNextPage") or page_info.get("endCursor") in (None, "", cursor):
            break
          cursor = page_info["endCursor"]

      if not relist_only:
        self._lots_cache = grouped
        self._lots_cache_ts = now
      return grouped
    except RuntimeError as e:
      if (
          ("429" in str(e) or "TOO_MANY_REQUESTS" in str(e))
          and not force_refresh and self._lots_cache is not None
      ):
        return self._lots_cache
      raise

  async def get_item_by_id(
      self, item_id: str, force_refresh: bool = False
  ) -> Optional[dict]:
    if force_refresh:
      data = await _fetch_item(self, item_id)
      node = (data or {}).get("item") or {}
      if node.get("id") != item_id or node.get("__typename", "MyItem") != "MyItem":
        return None
      owner = (node.get("user") or {}).get("id")
      if owner and self.my_user_id and owner != self.my_user_id:
        return None
      return node
    grouped = await self.get_all_lots_detailed()
    for cat_items in grouped.values():
      for it in cat_items:
        if it["id"] == item_id:
          return it
    return None

  async def get_item_by_slug(self, slug: str) -> Optional[dict]:
    """The ID in a sale may belong to a snapshot. Only accept the seller's live listing."""
    data = await _fetch_item(self, slug=slug)
    node = (data or {}).get("item") or {}
    if not node.get("id") or node.get("slug") != slug or node.get("__typename") != "MyItem":
      return None
    owner = (node.get("user") or {}).get("id")
    if self.my_user_id and owner != self.my_user_id:
      return None
    return node

  async def get_item_priority_statuses(
      self, item_id: str, item_price: int | float | str
  ) -> List[dict]:
    data = await self._read_query(
        "itemPriorityStatuses", self.ITEM_PRIORITY_STATUSES_HASH, self._TARIFFS_QUERY,
        {"itemId": item_id, "price": float(item_price)}, "/products/[slug]",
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
    result = await self._gql(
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
    if ((result or {}).get("increaseItemPriorityStatus") or {}).get("id") != item_id:
      raise RuntimeError("Playerok не подтвердил поднятие. Проверьте товар перед повтором.")
    return True

  async def publish_item(
      self,
      item_id: str,
      priority_status_id: Optional[str] = None,
      transaction_provider_id: str = "LOCAL",
  ) -> bool:
    if not priority_status_id:
      item = await self.get_item_by_id(item_id, force_refresh=True)
      if not item or item.get("status") in ("APPROVED", "ACTIVE", "PENDING_MODERATION", "PENDING_APPROVAL"):
        raise RuntimeError("Не удалось проверить товар.")
      statuses = await self.get_item_priority_statuses(item_id, item.get("price") or item.get("rawPrice"))
      # Callers without an explicit offer have not approved a charge.
      priority_status_id = next((t.get("id") for t in statuses
                                 if isinstance(t, dict) and t.get("id") and t.get("price") in (0, "0", "0.0", "0.00")
                                 and not isinstance(t.get("price"), bool)), None)
      if not priority_status_id:
        raise RuntimeError("Выберите тариф и подтвердите стоимость публикации в карточке товара.")

    query = """
        mutation publishItem($input: PublishItemInput!) {
          publishItem(input: $input) {
            id
            status
            __typename
          }
        }
        """
    data = await self._gql(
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
    published = (data or {}).get("publishItem") or {}
    if not published.get("id") or published.get("status") not in (
        "APPROVED", "ACTIVE", "PENDING_APPROVAL", "PENDING_MODERATION"
    ):
      raise RuntimeError("Playerok не подтвердил публикацию. Проверьте товар перед повтором.")
    return True

  async def unpublish_item(self, item_id: str) -> bool:
    query = """
        mutation archiveItem($input: ArchiveItemInput!) {
          archiveItem(input: $input) { id status }
        }
        """
    data = await self._gql("archiveItem", query, {"input": {"id": item_id}})
    self._invalidate_lots_cache()
    archived = (data or {}).get("archiveItem") or {}
    if archived.get("id") != item_id or archived.get("status") not in ("ARCHIVE", "DISCONTINUED", "DRAFT"):
      raise RuntimeError("Playerok не подтвердил снятие товара с продажи.")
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

  _DEAL_FIELDS = """
    id status direction hasProblem createdAt
    props { confirmationRestriction }
    quantity { quantity totalMinor }
    item { id slug name price ... on MyItem { priority } }
    chat { id }
    user { id username }
    logs { event createdAt user { role } }
  """

  @staticmethod
  def _deal(node):
    deal = dict(node)
    # Some Playerok responses encode hasProblem as "false"/"0".
    # An unrecognised value must not trigger automatic delivery.
    deal["hasProblem"] = str(node.get("hasProblem")).strip().lower() not in ("0", "false")
    quantity = node.get("quantity")
    total = None
    if isinstance(quantity, dict):
      total = quantity.get("totalMinor")
      quantity = quantity.get("quantity")
    deal["quantity"] = int(quantity) if quantity is not None else 1
    price = (node.get("item") or {}).get("price")
    deal["price"] = float(total) / 100 if total is not None else (
        float(price) if price is not None else None
    )
    return deal

  async def _fetch_deals_by_statuses(
      self, statuses: Optional[List[str]] = None, limit: Optional[int] = 40,
      *, fields: Optional[str] = None,
  ) -> List[dict]:
    if not self.my_user_id:
      self.my_user_id = (await self.get_account_info())["id"]
    query = """
        query deals($pagination: Pagination, $filter: ItemDealFilter!) {
          deals(pagination: $pagination, filter: $filter) {
            edges { node { #fields } }
            pageInfo { endCursor hasNextPage }
          }
        }
        """.replace("#fields", fields or self._DEAL_FIELDS)
    flt = {"userId": self.my_user_id, "direction": "OUT"}
    if statuses:
      flt["status"] = statuses

    result = {}
    cursor = None
    seen_cursors = set()
    while limit is None or len(result) < limit:
      pagination = {"first": 24 if limit is None else min(24, limit - len(result))}
      if cursor:
        pagination["after"] = cursor
      data = await self._gql("deals", query, {"pagination": pagination, "filter": flt})
      page = data.get("deals") or {}
      if limit is None and (not isinstance(page.get("edges"), list)
                            or "hasNextPage" not in (page.get("pageInfo") or {})):
        raise RuntimeError("Неполная страница открытых сделок")
      for edge in page.get("edges") or []:
        node = (edge or {}).get("node") or {}
        if (node.get("id") and node.get("direction") == "OUT"
            and (not statuses or node.get("status") in statuses)):
          result[node["id"]] = self._deal(node)
      info = page.get("pageInfo") or {}
      after = info.get("endCursor")
      if not info.get("hasNextPage"):
        break
      if not after or after in seen_cursors:
        if limit is None:
          raise RuntimeError("Playerok не вернул следующую страницу открытых сделок")
        break
      seen_cursors.add(after)
      cursor = after
    return list(result.values())[:limit]

  async def get_recent_deals(self, limit: int = 40) -> List[dict]:
    return await self._fetch_deals_by_statuses(None, limit=limit)

  async def sales_page_data(self, refresh=False):
    """Brief snapshot for consistent paging. Actions always re-read one live deal."""
    if not refresh and self._deals_cache and time.monotonic() - self._deals_cache[0] < 30:
      return self._deals_cache[1]
    result = await self.get_recent_deals(limit=100)
    self._deals_cache = time.monotonic(), result
    return result

  async def sales_totals(self, refresh=False):
    """Count all open seller deals independently of the 100-row history view."""
    cache = self._sales_totals_cache
    if not refresh and cache and time.monotonic() - cache[0] < 30:
      return cache[1]
    self._sales_totals_cache = None
    rows = await self._fetch_deals_by_statuses(
        ["PAID", "PENDING", "SENT"], limit=None,
        fields="id status direction quantity { totalMinor } item { price }",
    )
    waiting = [row for row in rows if row["status"] == "SENT"]
    total = sum((Decimal(str(row["price"])) for row in waiting if row["price"] is not None), Decimal(0))
    if any(row["price"] is None for row in waiting):
      total = None
    totals = (len(rows) - len(waiting), len(waiting), total)
    self._sales_totals_cache = time.monotonic(), totals
    return totals

  async def get_deal_by_id(self, deal_id: str) -> Optional[dict]:
    query = "query deal($id: UUID!) { deal(id: $id) { " + self._DEAL_FIELDS + " } }"
    node = (await self._gql("deal", query, {"id": deal_id})).get("deal")
    if not node or node.get("id") != deal_id or node.get("direction") != "OUT":
      return None
    return self._deal(node)

  async def get_paid_deals(self) -> List[dict]:
    return await self._fetch_deals_by_statuses(["PAID"], limit=30)

  async def get_unconfirmed_deals(self) -> List[dict]:
    return await self._fetch_deals_by_statuses(["SENT"], limit=50)

  async def get_recent_reviews(self, limit: int = 20) -> List[dict]:
    if not self.my_user_id:
      info = await self.get_account_info()
      self.my_user_id = info.get("id")

    query = """
      query testimonials($pagination: Pagination, $sort: Sort, $filter: TestimonialFilter!) {
        testimonials(pagination: $pagination, sort: $sort, filter: $filter) {
          edges { node { id rating text createdAt creator { username } deal { item { name } } } }
          pageInfo { endCursor hasNextPage }
        }
      }"""
    result = {}
    limit = min(100, max(0, limit))
    cursor = None
    while len(result) < limit:
      variables = {
          "pagination": {"first": min(24, limit - len(result)), "after": cursor},
          "filter": {"userId": self.my_user_id, "hasComment": False, "status": ["APPROVED"]},
          "sort": {"direction": "DESC", "field": "createdAt"},
          "hasSupportAccess": False,
      }
      data = await self._read_query("testimonials", self.TESTIMONIALS_HASH, query,
                                    variables, "/profile/[username]/reviews")
      page = data.get("testimonials") or {}
      before = len(result)
      for edge in page.get("edges") or []:
        node = (edge or {}).get("node") or {}
        if not node.get("id"):
          continue
        item = (node.get("deal") or {}).get("item") or node.get("item") or {}
        creator = node.get("creator") or node.get("user") or {}
        result[node["id"]] = {
            "id": node["id"], "rating": node.get("rating"), "text": node.get("text") or "",
            "createdAt": node.get("createdAt") or "",
            "user": {"username": creator.get("username") or "Покупатель"},
            "item": {"name": item.get("name") or "Товар"},
        }
      info = page.get("pageInfo") or {}
      after = info.get("endCursor")
      if not info.get("hasNextPage") or not after or cursor == after or len(result) == before:
        break
      cursor = after
    return list(result.values())[:limit]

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
        "userChats", query, {"pagination": {"first": 24}},
        {"deal": "deal { id }", "moderator": "moderator { id }", "createdAt": "createdAt",
         "images": "images { id url }", "imageLinks": "imageLinks"},
    )
    chats = [e["node"] for e in (data.get("chats") or {}).get("edges") or [] if e and e.get("node")]
    for chat in chats:
      normalize_media(chat.get("lastMessage"))
    return chats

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
                #extra
              }
            }
          }
        }
        """
    data = await self._notification_query("chatMessages", query, {
        "filter": {"chatId": chat_id}, "pagination": {"first": min(24, max(1, limit))}
    }, {"images": "images { id url }", "imageLinks": "imageLinks", "deal": "deal { id }"})
    edges = (data.get("chatMessages") or {}).get("edges", [])
    messages = [normalize_media(e["node"]) for e in edges or [] if e and e.get("node")]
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

    return await self._create_message(chat_id, final_text, [])

  async def _create_message(self, chat_id, text, images):
    query = """
        mutation createChatMessage($input: CreateChatMessageInput!) {
          createChatMessage(input: $input) { id }
        }
        """
    data = await self._gql("createChatMessage", query, {
        "input": {"chatId": chat_id, "text": text, "imagesIds": images}
    })
    mid = (data.get("createChatMessage") or {}).get("id")
    if not mid:
      raise RuntimeError("Отправка не подтверждена. Проверьте историю чата.")
    return mid

  async def send_chat_image(self, chat_id, data, filename, caption=""):
    return await upload_image(self, chat_id, data, caption)

  async def get_chat_image(self, url):
    return await download_image(url)

  def deal_lock(self, deal_id):
    """Serialize a manual decision with the worker handling the same sale."""
    return self._deal_locks[hash(deal_id) % len(self._deal_locks)]

  async def confirm_deal_sent(self, deal_id: str):
    return await self._change_deal(deal_id, "SENT")

  async def refund_deal(self, deal_id: str):
    return await self._change_deal(deal_id, "ROLLED_BACK")

  async def _change_deal(self, deal_id, status):
    query = """
        mutation updateDeal($input: UpdateItemDealInput!) {
          updateDeal(input: $input) { id status }
        }
        """
    result = await self._gql("updateDeal", query, {"input": {"id": deal_id, "status": status}})
    self._deals_cache = None
    self._sales_totals_cache = None
    updated = (result or {}).get("updateDeal") or {}
    return updated.get("id") == deal_id and updated.get("status") == status
